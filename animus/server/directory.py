"""Directory providers for corporate areas: Entra ID and Linux ADs.

"AD Linux" is not one thing — the providers below are deliberately
separate, because each one authenticates and enumerates groups
differently:

* ``entra`` — Entra ID / Azure AD (cloud). OIDC + Microsoft Graph.
* ``openldap`` — plain LDAP (``groupOfNames`` / ``groupOfUniqueNames`` /
  ``posixGroup``). Service-account bind + user bind to validate a
  password. **AD passwords are never stored.**
* ``freeipa`` — LDAP + Kerberos + HBAC. Group lookup over LDAP;
  HBAC is respected at authorization time.
* ``sssd_ad`` — Microsoft AD on-prem, host joined with ``realmd`` /
  ``sssd``. Kerberos ticket for SSO; group lookup via ``id``/``getent``.
* ``samba_ad`` — Samba AD DC. Kerberos + LDAP, same protocol as AD.

Common rules (see ``docs/MULTIUSER.md``):
* OIDC first whenever it exists; LDAP/Kerberos only where there is no OIDC.
* Group sync is eventual (login + periodic job, default 15 min).
  Revocation has a window — the admin can force ``revoke_now``.
* A group that disappears from the directory never deletes its area;
  it is flagged orphaned in the admin panel.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from typing import Any

from ..multitenant import (
    AUTH_ENTRA_OIDC, AUTH_LDAP, PROVIDER_ENTRA, PROVIDER_FREEIPA,
    PROVIDER_OPENLDAP, PROVIDER_SAMBA_AD, PROVIDER_SSSD_AD,
    get_or_create_user, log_audit,
)


class DirectoryError(RuntimeError):
    """Directory is unreachable, misconfigured, or refused the bind."""


class DirectoryProvider:
    """One directory source. Implementations are read-only against the
    directory itself; all Animus-side state lives in our own tables."""

    provider: str = ""

    def authenticate(self, username: str, password: str) -> dict | None:
        """Validate credentials. Returns a user dict or ``None``."""
        raise NotImplementedError

    def groups_for_user(self, username: str) -> list[str]:
        """External group identifiers (Graph id, DN, or name)."""
        raise NotImplementedError

    def group_members(self, group_external_id: str) -> list[str]:
        """Usernames in a group (used by the sync job)."""
        raise NotImplementedError


# ── Entra ID / Graph ────────────────────────────────────────────────

class EntraGraphProvider(DirectoryProvider):
    provider = PROVIDER_ENTRA

    def __init__(self, oidc):
        self._oidc = oidc

    def _service_token(self) -> str:
        return self._oidc.client_credentials_token()

    def authenticate(self, username: str, password: str) -> dict | None:
        # Entra ID has no password endpoint for users; humans authenticate
        # via OIDC (see animus.server.oidc). This provider only syncs.
        raise DirectoryError(
            "Entra ID users authenticate via OIDC, not via a directory password bind")

    def groups_for_user(self, username: str) -> list[str]:
        token = self._service_token()
        return [g.get("id", "") for g in self._oidc.graph_member_of(token, username)
                if g.get("@odata.type", "").endswith("group")]

    def group_members(self, group_external_id: str) -> list[str]:
        import httpx

        from .oidc import GRAPH_HOST

        token = self._service_token()
        headers = {"Authorization": f"Bearer {token}"}
        members: list[str] = []
        url = f"https://{GRAPH_HOST}/v1.0/groups/{group_external_id}/members"
        with httpx.Client(timeout=10.0) as client:
            while url:
                resp = client.get(url, headers=headers)
                resp.raise_for_status()
                page = resp.json()
                members.extend(m.get("userPrincipalName", "") for m in page.get("value", []))
                url = page.get("@odata.nextLink", "")
        return [m for m in members if m]


# ── LDAP (OpenLDAP / FreeIPA / Samba AD) ────────────────────────────

class LDAPProvider(DirectoryProvider):
    """Generic LDAP bind provider. ``group_class`` / ``member_attr``
    distinguish OpenLDAP (groupOfNames/member), FreeIPA (groupOfNames/
    member + memberOf) and Samba AD (group/member + memberOf)."""

    def __init__(self, *, provider: str, url: str, bind_dn: str,
                 bind_password: str, base_dn: str,
                 user_filter: str = "(uid={username})",
                 group_class: str = "groupOfNames",
                 member_attr: str = "member"):
        if provider not in (PROVIDER_OPENLDAP, PROVIDER_FREEIPA, PROVIDER_SAMBA_AD):
            raise ValueError(f"not an LDAP provider: {provider}")
        self.provider = provider
        self.url = url
        self.bind_dn = bind_dn
        self.bind_password = bind_password
        self.base_dn = base_dn
        self.user_filter = user_filter
        self.group_class = group_class
        self.member_attr = member_attr

    def _connection(self):
        try:
            from ldap3 import ALL, Connection, Server, Tls
            import ssl
        except ImportError as exc:  # pragma: no cover - optional dep
            raise DirectoryError(
                "ldap3 is not installed; add it (pip install ldap3) to use LDAP directories"
            ) from exc
        use_ssl = self.url.startswith("ldaps://")
        server = Server(self.url, get_info=ALL, use_ssl=use_ssl,
                        tls=Tls(validate=ssl.CERT_REQUIRED) if use_ssl else None)
        conn = Connection(server, user=self.bind_dn, password=self.bind_password,
                          auto_bind=True)
        return conn

    def _find_user_dn(self, conn, username: str) -> str | None:
        conn.search(self.base_dn, self.user_filter.format(username=username),
                    attributes=["dn"])
        return conn.entries[0].entry_dn if conn.entries else None

    def authenticate(self, username: str, password: str) -> dict | None:
        # Bind as the user to validate the password; the password is
        # never persisted — the connection is discarded immediately.
        from ldap3 import Connection, Server

        conn = self._connection()
        try:
            user_dn = self._find_user_dn(conn, username)
            if not user_dn:
                return None
            server = Server(self.url)
            user_conn = Connection(server, user=user_dn, password=password,
                                   auto_bind=True)
            user_conn.unbind()
            return {"username": username, "dn": user_dn}
        except Exception:
            return None
        finally:
            conn.unbind()

    def groups_for_user(self, username: str) -> list[str]:
        conn = self._connection()
        try:
            user_dn = self._find_user_dn(conn, username)
            if not user_dn:
                return []
            conn.search(self.base_dn,
                        f"(&(objectClass={self.group_class})({self.member_attr}={user_dn}))",
                        attributes=["dn"])
            return [e.entry_dn for e in conn.entries]
        finally:
            conn.unbind()

    def group_members(self, group_external_id: str) -> list[str]:
        conn = self._connection()
        try:
            conn.search(group_external_id, "(objectClass=*)",
                        attributes=[self.member_attr])
            if not conn.entries:
                return []
            members = conn.entries[0][self.member_attr].values or []
            return [str(m) for m in members]
        finally:
            conn.unbind()


# ── SSSD (AD on-prem, host-joined) ──────────────────────────────────

class SSSDProvider(DirectoryProvider):
    """Microsoft AD via the local SSSD stack. Read-only, local host only:
    group lookup shells out to ``id`` / ``getent``. Kerberos tickets
    (GSSAPI) authenticate the human at login; this provider never sees
    a password."""

    provider = PROVIDER_SSSD_AD

    def authenticate(self, username: str, password: str) -> dict | None:
        raise DirectoryError(
            "SSSD users authenticate with a Kerberos ticket (kinit/GSSAPI), "
            "not with a password bind")

    def groups_for_user(self, username: str) -> list[str]:
        try:
            out = subprocess.run(["id", "-Gn", username], capture_output=True,
                                 text=True, timeout=10, check=True).stdout
        except (subprocess.CalledProcessError, FileNotFoundError, OSError) as exc:
            raise DirectoryError(f"sssd lookup failed for {username}: {exc}") from exc
        return [g for g in out.split() if g]

    def group_members(self, group_external_id: str) -> list[str]:
        try:
            out = subprocess.run(["getent", "group", group_external_id],
                                 capture_output=True, text=True, timeout=10,
                                 check=True).stdout
        except (subprocess.CalledProcessError, FileNotFoundError, OSError) as exc:
            raise DirectoryError(f"sssd lookup failed for group {group_external_id}: {exc}") from exc
        parts = out.strip().split(":")
        members = parts[3].split(",") if len(parts) > 3 and parts[3] else []
        return [m for m in members if m]


# ── Factory / sync ──────────────────────────────────────────────────

def provider_from_config(config) -> DirectoryProvider:
    """Build the configured directory provider.

    ``config.directory_provider``: entra | openldap | freeipa | sssd_ad |
    samba_ad. Entra needs ``ANIMUS_ENTRA_*`` env; LDAP needs
    ``ANIMUS_LDAP_*`` env (see ``animus/config.py``).
    """
    from .oidc import EntraOIDC

    provider = (getattr(config, "directory_provider", "") or "").strip()
    if provider == PROVIDER_ENTRA:
        return EntraGraphProvider(EntraOIDC.from_env())
    if provider in (PROVIDER_OPENLDAP, PROVIDER_FREEIPA, PROVIDER_SAMBA_AD):
        return LDAPProvider(
            provider=provider,
            url=config.ldap_url,
            bind_dn=config.ldap_bind_dn,
            bind_password=config.ldap_bind_password,
            base_dn=config.ldap_base_dn,
            group_class="groupOfNames" if provider != PROVIDER_SAMBA_AD else "group",
            member_attr="member",
        )
    if provider == PROVIDER_SSSD_AD:
        return SSSDProvider()
    raise ValueError(f"unknown directory provider: {provider!r}")


def sync_groups(conn: sqlite3.Connection, provider: DirectoryProvider,
                *, actor_user_id: str = "system") -> dict:
    """Sync every mapped group into ``user_groups`` + memberships.

    For each ``group_mappings`` row: resolve the group's current members,
    upsert their ``user_groups`` rows, and grant the mapped role on every
    workspace of the mapped area. Users who left the group lose the
    group-derived grant on the next sync (direct memberships are kept).
    Returns ``{"groups": n, "granted": n, "revoked": n}``.
    """
    import datetime

    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    mappings = conn.execute(
        "SELECT id, area_id, provider, group_external_id, role FROM group_mappings"
    ).fetchall()
    granted = revoked = 0
    for mapping in mappings:
        if mapping["provider"] != provider.provider:
            continue
        try:
            members = provider.group_members(mapping["group_external_id"])
        except DirectoryError:
            continue
        area_id = mapping["area_id"]
        workspaces = [r[0] for r in conn.execute(
            "SELECT id FROM workspaces WHERE area_id = ?", (area_id,)).fetchall()]
        seen: set[str] = set()
        for username in members:
            user_id = get_or_create_user(
                conn, auth_provider=AUTH_LDAP if provider.provider != PROVIDER_ENTRA else AUTH_ENTRA_OIDC,
                subject=username, email=username, display_name=username)
            seen.add(user_id)
            conn.execute(
                "INSERT OR REPLACE INTO user_groups (user_id, provider, group_external_id, synced_at)"
                " VALUES (?, ?, ?, ?)",
                (user_id, provider.provider, mapping["group_external_id"], now),
            )
            for ws_id in workspaces:
                before = conn.execute(
                    "SELECT role FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
                    (ws_id, user_id)).fetchone()
                if before is None:
                    conn.execute(
                        "INSERT INTO workspace_members (workspace_id, user_id, role, via, granted_by)"
                        " VALUES (?, ?, ?, 'group', ?)",
                        (ws_id, user_id, mapping["role"], "group:" + mapping["id"]),
                    )
                    granted += 1
        # Revoke group-derived grants for users no longer in the group.
        stale = conn.execute(
            """SELECT wm.workspace_id, wm.user_id FROM workspace_members wm
               JOIN workspaces w ON w.id = wm.workspace_id
               WHERE w.area_id = ? AND wm.via = 'group'""",
            (area_id,)).fetchall()
        for ws_id, user_id in stale:
            if user_id not in seen:
                conn.execute(
                    "DELETE FROM workspace_members WHERE workspace_id = ? AND user_id = ? AND via = 'group'",
                    (ws_id, user_id))
                revoked += 1
        conn.execute(
            "UPDATE group_mappings SET last_sync_at = ? WHERE id = ?",
            (now, mapping["id"]),
        )
    log_audit(conn, actor_user_id, "directory.sync", "", "",
              f"provider={provider.provider} granted={granted} revoked={revoked}")
    conn.commit()
    return {"groups": len(mappings), "granted": granted, "revoked": revoked}


def revoke_user_now(conn: sqlite3.Connection, user_id: str,
                    *, actor_user_id: str = "") -> int:
    """Immediate revocation: drop every group-derived grant for a user
    right now instead of waiting for the next sync window."""
    cur = conn.execute(
        "DELETE FROM workspace_members WHERE user_id = ? AND via = 'group'",
        (user_id,),
    )
    conn.execute(
        "DELETE FROM user_groups WHERE user_id = ?", (user_id,))
    log_audit(conn, actor_user_id, "directory.revoke_now", "", "", user_id)
    conn.commit()
    return cur.rowcount


def env_for_provider(provider: str) -> dict[str, Any]:
    """Documented environment for each provider (used by docs/CLI)."""
    base = {"ANIMUS_DIRECTORY_PROVIDER": provider}
    if provider == PROVIDER_ENTRA:
        base.update({
            "ANIMUS_ENTRA_TENANT_ID": "<tenant id>",
            "ANIMUS_ENTRA_CLIENT_ID": "<app id>",
            "ANIMUS_ENTRA_CLIENT_SECRET": "<secret>",
        })
    elif provider in (PROVIDER_OPENLDAP, PROVIDER_FREEIPA, PROVIDER_SAMBA_AD):
        base.update({
            "ANIMUS_LDAP_URL": "ldaps://ldap.example.com",
            "ANIMUS_LDAP_BIND_DN": "cn=animus,ou=services,dc=example,dc=com",
            "ANIMUS_LDAP_BIND_PASSWORD": "<service password>",
            "ANIMUS_LDAP_BASE_DN": "dc=example,dc=com",
        })
    return base
