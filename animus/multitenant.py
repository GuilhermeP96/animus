"""Multi-user / multi-instance model for Animus.

Feature branch ``feature/multiusuario-workspaces-ad`` (Animus 0.10.0).

Model (see ``docs/MULTIUSER.md`` and ``PLANO.md``):

* One server process hosts **N independent instances**. An instance is one
  SQLite database (+ its own FTS5 index), one peer-key registry and one
  peer secret. Routing is by path prefix ``/i/<instance_id>/`` or by the
  ``X-Animus-Instance`` header; anything else resolves to ``default``.
* Each instance has **tenants** (personal or corporate), **users** and
  three kinds of **area**:
  1. ``private`` — exactly 1 user, N workspaces, never shareable.
  2. ``user_shared`` — M users, invited by the owner (directly or by link).
  3. ``group_managed`` — M users, membership driven by directory groups
     (Entra ID / Azure AD, OpenLDAP, FreeIPA, SSSD+AD, Samba AD).
* A **workspace** belongs to exactly one area at a time. Transferring it
  moves the pointer (``area_id``) with an audit record — the memories do
  not move and are never copied.
* Sharing is **by link / by reference**: a memory exists exactly once, in
  its origin workspace. A link is a revocable, expirable grant that
  resolves to a membership; sync by link deduplicates on ``memory.id``.
  There is no local permanent copy of linked content.

This module is deliberately dependency-free (stdlib + sqlite3) so the
indexer, the server and the tests can all use it. It never trusts data
held by a client: every read re-checks the grant in the database.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import time
import uuid
from dataclasses import dataclass, field

# ── Identifiers / defaults ──────────────────────────────────────────

DEFAULT_TENANT_ID = "default"
DEFAULT_INSTANCE_ID = "default"
DEFAULT_AREA_ID = "private-default"
DEFAULT_USER_ID = "default-user"

AREA_PRIVATE = "private"
AREA_USER_SHARED = "user_shared"
AREA_GROUP_MANAGED = "group_managed"
AREA_KINDS = (AREA_PRIVATE, AREA_USER_SHARED, AREA_GROUP_MANAGED)

ROLE_OWNER = "owner"
ROLE_EDITOR = "editor"
ROLE_VIEWER = "viewer"
ROLES = (ROLE_OWNER, ROLE_EDITOR, ROLE_VIEWER)
_ROLE_RANK = {ROLE_VIEWER: 1, ROLE_EDITOR: 2, ROLE_OWNER: 3}

PROVIDER_ENTRA = "entra"
PROVIDER_OPENLDAP = "openldap"
PROVIDER_FREEIPA = "freeipa"
PROVIDER_SSSD_AD = "sssd_ad"
PROVIDER_SAMBA_AD = "samba_ad"
DIRECTORY_PROVIDERS = (
    PROVIDER_ENTRA, PROVIDER_OPENLDAP, PROVIDER_FREEIPA,
    PROVIDER_SSSD_AD, PROVIDER_SAMBA_AD,
)

AUTH_ENTRA_OIDC = "entra_oidc"
AUTH_LDAP = "ldap"
AUTH_LOCAL = "local"


class AccessDenied(PermissionError):
    """Raised when a user has no grant for a workspace/area."""


class InvalidArea(PermissionError):
    """Raised when an operation violates an area's rules (e.g. a second
    user in a private area, or a link from a private workspace)."""


def _now_iso() -> str:
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


# ── Schema ──────────────────────────────────────────────────────────

_MULTITENANT_TABLES = """
CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'personal',
    name TEXT NOT NULL DEFAULT '',
    entra_tenant_id TEXT DEFAULT '',
    ad_domain TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    subject TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    auth_provider TEXT NOT NULL DEFAULT 'local',
    external_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    disabled_at TEXT
);
CREATE TABLE IF NOT EXISTS instances (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    name TEXT NOT NULL DEFAULT '',
    db_path TEXT NOT NULL DEFAULT '',
    storage_path TEXT NOT NULL DEFAULT '',
    kms_key_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS areas (
    id TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL DEFAULT 'default',
    tenant_id TEXT NOT NULL DEFAULT 'default',
    kind TEXT NOT NULL DEFAULT 'private',
    owner_user_id TEXT,
    entra_group_id TEXT DEFAULT '',
    ad_group_dn TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY,
    area_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    owner_user_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspace_identities (
    area_id TEXT NOT NULL,
    external_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (area_id, external_id)
);
CREATE TABLE IF NOT EXISTS workspace_aliases (
    workspace_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    source_type TEXT NOT NULL,
    alias TEXT NOT NULL,
    alias_key TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (workspace_id, node_id, source_type, alias)
);
CREATE INDEX IF NOT EXISTS idx_workspace_alias_source
    ON workspace_aliases(node_id, source_type, alias_key, approved);
CREATE TABLE IF NOT EXISTS workspace_members (
    workspace_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer',
    via TEXT NOT NULL DEFAULT 'direct',
    granted_by TEXT NOT NULL DEFAULT '',
    expires_at TEXT,
    PRIMARY KEY (workspace_id, user_id)
);
CREATE TABLE IF NOT EXISTS workspace_links (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL DEFAULT 'viewer',
    expires_at TEXT,
    max_uses INTEGER,
    uses INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS workspace_refs (
    workspace_id TEXT NOT NULL,
    source_workspace_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    PRIMARY KEY (workspace_id, memory_id)
);
CREATE TABLE IF NOT EXISTS group_mappings (
    id TEXT PRIMARY KEY,
    area_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    group_external_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer',
    last_sync_at TEXT
);
CREATE TABLE IF NOT EXISTS user_groups (
    user_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    group_external_id TEXT NOT NULL,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (user_id, provider, group_external_id)
);
CREATE TABLE IF NOT EXISTS node_users (
    instance_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    PRIMARY KEY (instance_id, node_id)
);
CREATE TABLE IF NOT EXISTS peer_workspace_permissions (
    instance_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)),
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (instance_id, node_id, user_id, workspace_id)
);
CREATE TABLE IF NOT EXISTS connector_workspaces (
    user_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    workspace_ids TEXT,
    workspace_notes TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (user_id, client_id)
);
CREATE TABLE IF NOT EXISTS account_peer_keys (
    node_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    secret TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS peer_login_requests (
    code TEXT PRIMARY KEY,
    poll_hash TEXT NOT NULL UNIQUE,
    node_id TEXT NOT NULL,
    node_name TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    approved_user TEXT,
    purpose TEXT NOT NULL DEFAULT 'enrollment'
);
CREATE TABLE IF NOT EXISTS audit_log (
    id TEXT PRIMARY KEY,
    at TEXT NOT NULL,
    actor_user_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT '',
    area_id TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_workspaces_area ON workspaces(area_id);
CREATE INDEX IF NOT EXISTS idx_members_user ON workspace_members(user_id);
CREATE INDEX IF NOT EXISTS idx_links_workspace ON workspace_links(workspace_id);
CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at);
"""

_MEMORY_COLUMNS = (
    ("tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
    ("instance_id", "TEXT NOT NULL DEFAULT 'default'"),
    ("area_id", "TEXT NOT NULL DEFAULT 'private-default'"),
    ("workspace_id", "TEXT"),
    ("owner_user_id", "TEXT NOT NULL DEFAULT ''"),
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def ensure_multitenant_schema(conn: sqlite3.Connection) -> None:
    """Create the multi-user tables and migrate ``memories``/``sync_state``.

    Idempotent and safe to run on a legacy single-user database: new
    columns are nullable-or-defaulted, and the legacy rows keep working
    under the ``default`` tenant / instance / private area.
    """
    conn.executescript(_MULTITENANT_TABLES)
    connector_columns = _table_columns(conn, "connector_workspaces")
    if "workspace_ids" not in connector_columns:
        conn.execute("ALTER TABLE connector_workspaces ADD COLUMN workspace_ids TEXT")
    if "workspace_notes" not in connector_columns:
        conn.execute("ALTER TABLE connector_workspaces ADD COLUMN workspace_notes TEXT NOT NULL DEFAULT '{}'")
    if "purpose" not in _table_columns(conn, "peer_login_requests"):
        conn.execute("ALTER TABLE peer_login_requests ADD COLUMN purpose TEXT NOT NULL DEFAULT 'enrollment'")
    existing = _table_columns(conn, "memories")
    for name, ddl in _MEMORY_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {ddl}")
    for name, ddl in (
        ("instance_id", "TEXT NOT NULL DEFAULT 'default'"),
    ):
        if "sync_state" in {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}:
            if name not in _table_columns(conn, "sync_state"):
                conn.execute(f"ALTER TABLE sync_state ADD COLUMN {name} {ddl}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_workspace_id ON memories(workspace_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_tenant ON memories(tenant_id, instance_id)"
    )
    now = _now_iso()
    conn.execute(
        "INSERT OR IGNORE INTO tenants (id, kind, name, created_at) VALUES (?, 'personal', 'Default', ?)",
        (DEFAULT_TENANT_ID, now),
    )
    conn.execute(
        "INSERT OR IGNORE INTO instances (id, tenant_id, name, created_at) VALUES (?, ?, 'default', ?)",
        (DEFAULT_INSTANCE_ID, DEFAULT_TENANT_ID, now),
    )
    conn.execute(
        "INSERT OR IGNORE INTO users (id, subject, email, display_name, auth_provider, created_at)"
        " VALUES (?, '', '', 'Default user', 'local', ?)",
        (DEFAULT_USER_ID, now),
    )
    conn.execute(
        "INSERT OR IGNORE INTO areas (id, instance_id, tenant_id, kind, owner_user_id, created_at)"
        " VALUES (?, ?, ?, 'private', ?, ?)",
        (DEFAULT_AREA_ID, DEFAULT_INSTANCE_ID, DEFAULT_TENANT_ID, DEFAULT_USER_ID, now),
    )
    conn.commit()


# ── Audit ───────────────────────────────────────────────────────────

def log_audit(conn: sqlite3.Connection, actor_user_id: str, action: str,
              workspace_id: str = "", area_id: str = "", detail: str = "") -> None:
    conn.execute(
        "INSERT INTO audit_log (id, at, actor_user_id, action, workspace_id, area_id, detail)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (_new_id("audit"), _now_iso(), actor_user_id, action, workspace_id, area_id, detail),
    )


# ── Tenants / users / instances / areas / workspaces ────────────────

def create_tenant(conn: sqlite3.Connection, *, kind: str = "personal",
                  name: str = "", entra_tenant_id: str = "",
                  ad_domain: str = "") -> str:
    tenant_id = _new_id("tenant")
    conn.execute(
        "INSERT INTO tenants (id, kind, name, entra_tenant_id, ad_domain, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (tenant_id, kind, name, entra_tenant_id, ad_domain, _now_iso()),
    )
    conn.commit()
    return tenant_id


def create_user(conn: sqlite3.Connection, *, subject: str = "", email: str = "",
                display_name: str = "", auth_provider: str = AUTH_LOCAL,
                external_id: str = "") -> str:
    user_id = _new_id("user")
    conn.execute(
        "INSERT INTO users (id, subject, email, display_name, auth_provider, external_id, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user_id, subject, email, display_name, auth_provider, external_id, _now_iso()),
    )
    conn.commit()
    return user_id


def claim_legacy_owner(conn: sqlite3.Connection, *, subject: str,
                       email: str = "", display_name: str = "",
                       legacy_node_ids: tuple[str, ...] = ()) -> str:
    """Bind the existing owner ID to Entra without moving memories or peers."""
    with conn:
        unclaimed = conn.execute(
            "SELECT 1 FROM users WHERE id = ? AND auth_provider = 'local' AND subject = ''",
            (DEFAULT_USER_ID,),
        ).fetchone()
        updated = conn.execute(
            "UPDATE users SET auth_provider = ?, subject = ?, external_id = ?,"
            " email = ?, display_name = ?"
            " WHERE id = ? AND disabled_at IS NULL AND ("
            " (auth_provider = 'local' AND subject = '') OR"
            " (auth_provider = ? AND subject = ?))"
            " AND NOT EXISTS (SELECT 1 FROM users"
            " WHERE auth_provider = ? AND subject = ? AND id != ?)",
            (AUTH_ENTRA_OIDC, subject, subject, email, display_name, DEFAULT_USER_ID,
             AUTH_ENTRA_OIDC, subject, AUTH_ENTRA_OIDC, subject, DEFAULT_USER_ID),
        )
        if updated.rowcount != 1:
            raise AccessDenied("Legacy ownership is already assigned or disabled")
        if unclaimed:
            conn.executemany(
                "INSERT OR IGNORE INTO node_users (instance_id, node_id, user_id) VALUES (?, ?, ?)",
                [(DEFAULT_INSTANCE_ID, node_id, DEFAULT_USER_ID) for node_id in legacy_node_ids],
            )
    return DEFAULT_USER_ID


def get_or_create_user(conn: sqlite3.Connection, *, auth_provider: str,
                       subject: str, email: str = "",
                       display_name: str = "") -> str:
    row = conn.execute(
        "SELECT id FROM users WHERE auth_provider = ? AND subject = ?",
        (auth_provider, subject),
    ).fetchone()
    if row:
        return row[0]
    return create_user(conn, subject=subject, email=email,
                       display_name=display_name or email or subject,
                       auth_provider=auth_provider, external_id=subject)


def create_instance(conn: sqlite3.Connection, *, tenant_id: str = DEFAULT_TENANT_ID,
                    name: str = "", db_path: str = "",
                    storage_path: str = "", kms_key_id: str = "") -> str:
    instance_id = _new_id("inst")
    conn.execute(
        "INSERT INTO instances (id, tenant_id, name, db_path, storage_path, kms_key_id, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (instance_id, tenant_id, name, db_path, storage_path, kms_key_id, _now_iso()),
    )
    conn.commit()
    return instance_id


def create_area(conn: sqlite3.Connection, *, instance_id: str = DEFAULT_INSTANCE_ID,
                tenant_id: str = DEFAULT_TENANT_ID, kind: str = AREA_PRIVATE,
                owner_user_id: str | None = None, entra_group_id: str = "",
                ad_group_dn: str = "") -> str:
    if kind not in AREA_KINDS:
        raise ValueError(f"unknown area kind: {kind}")
    if kind == AREA_PRIVATE and not owner_user_id:
        raise ValueError("a private area needs exactly one owner")
    if kind == AREA_GROUP_MANAGED and not (entra_group_id or ad_group_dn):
        raise ValueError("a group-managed area needs a group identifier")
    area_id = _new_id("area")
    conn.execute(
        "INSERT INTO areas (id, instance_id, tenant_id, kind, owner_user_id, entra_group_id, ad_group_dn, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (area_id, instance_id, tenant_id, kind, owner_user_id, entra_group_id, ad_group_dn, _now_iso()),
    )
    conn.commit()
    return area_id


def create_workspace(conn: sqlite3.Connection, *, area_id: str, name: str,
                     owner_user_id: str, commit: bool = True) -> str:
    """Create a workspace inside an area. Any area holds N workspaces."""
    row = conn.execute("SELECT kind FROM areas WHERE id = ?", (area_id,)).fetchone()
    if row is None:
        raise ValueError(f"unknown area: {area_id}")
    workspace_id = _new_id("ws")
    conn.execute(
        "INSERT INTO workspaces (id, area_id, name, owner_user_id, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (workspace_id, area_id, name, owner_user_id, _now_iso()),
    )
    conn.execute(
        "INSERT INTO workspace_members (workspace_id, user_id, role, via, granted_by)"
        " VALUES (?, ?, 'owner', 'direct', ?)",
        (workspace_id, owner_user_id, owner_user_id),
    )
    log_audit(conn, owner_user_id, "workspace.create", workspace_id, area_id, name)
    if commit:
        conn.commit()
    return workspace_id


def workspace_for_name(conn: sqlite3.Connection, *, area_id: str, name: str,
                       owner_user_id: str, commit: bool = True) -> str:
    """Get-or-create a workspace by name inside an area (migration path:
    legacy ``workspace`` strings become real workspaces)."""
    row = conn.execute(
        """SELECT w.id FROM workspaces w
           WHERE w.area_id = ? AND w.name = ? AND NOT EXISTS (
               SELECT 1 FROM workspace_identities i WHERE i.workspace_id = w.id
           )""",
        (area_id, (name or "").strip() or "default"),
    ).fetchone()
    if row:
        return row[0]
    return create_workspace(conn, area_id=area_id,
                            name=(name or "").strip() or "default",
                            owner_user_id=owner_user_id, commit=commit)


def area_kind(conn: sqlite3.Connection, area_id: str) -> str | None:
    row = conn.execute("SELECT kind FROM areas WHERE id = ?", (area_id,)).fetchone()
    return row[0] if row else None


def workspace_area(conn: sqlite3.Connection, workspace_id: str) -> str | None:
    row = conn.execute(
        "SELECT area_id FROM workspaces WHERE id = ?", (workspace_id,)
    ).fetchone()
    return row[0] if row else None


# ── Membership / RBAC ───────────────────────────────────────────────

def add_member(conn: sqlite3.Connection, *, workspace_id: str, user_id: str,
               role: str = ROLE_VIEWER, via: str = "direct",
               granted_by: str = "", expires_at: str | None = None) -> None:
    """Add a user to a workspace. A private area never accepts a second
    user — not directly, not by link, not by group."""
    if role not in ROLES:
        raise ValueError(f"unknown role: {role}")
    area_id = workspace_area(conn, workspace_id)
    if area_id is None:
        raise ValueError(f"unknown workspace: {workspace_id}")
    if area_kind(conn, area_id) == AREA_PRIVATE:
        owner = conn.execute(
            "SELECT owner_user_id FROM workspaces WHERE id = ?", (workspace_id,)
        ).fetchone()[0]
        if user_id != owner:
            raise InvalidArea("a private workspace accepts only its owner")
    conn.execute(
        "INSERT OR REPLACE INTO workspace_members (workspace_id, user_id, role, via, granted_by, expires_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (workspace_id, user_id, role, via, granted_by, expires_at),
    )
    log_audit(conn, granted_by or user_id, "member.add", workspace_id, area_id,
              f"{user_id} as {role} via {via}")
    conn.commit()


def remove_member(conn: sqlite3.Connection, *, workspace_id: str, user_id: str,
                  actor_user_id: str = "") -> None:
    conn.execute(
        "DELETE FROM workspace_members WHERE workspace_id = ? AND user_id = ?",
        (workspace_id, user_id),
    )
    area_id = workspace_area(conn, workspace_id) or ""
    log_audit(conn, actor_user_id, "member.remove", workspace_id, area_id, user_id)
    conn.commit()


def member_role(conn: sqlite3.Connection, workspace_id: str, user_id: str) -> str | None:
    row = conn.execute(
        "SELECT role FROM workspace_members WHERE workspace_id = ? AND user_id = ?"
        " AND (expires_at IS NULL OR expires_at > ?)",
        (workspace_id, user_id, _now_iso()),
    ).fetchone()
    return row[0] if row else None


def _group_role(conn: sqlite3.Connection, user_id: str, area_id: str) -> str | None:
    """Best role granted to a user through directory groups mapped to an area."""
    row = conn.execute(
        """SELECT gm.role FROM group_mappings gm
           JOIN user_groups ug ON ug.provider = gm.provider
             AND ug.group_external_id = gm.group_external_id
           WHERE gm.area_id = ? AND ug.user_id = ?""",
        (area_id, user_id),
    ).fetchall()
    if not row:
        return None
    return max((r[0] for r in row), key=lambda r: _ROLE_RANK.get(r, 0))


def effective_role(conn: sqlite3.Connection, workspace_id: str, user_id: str) -> str | None:
    """Direct membership wins; otherwise the best group-mapped role for the
    workspace's area. ``None`` means no access at all."""
    direct = member_role(conn, workspace_id, user_id)
    if direct:
        return direct
    area_id = workspace_area(conn, workspace_id)
    if area_id is None:
        return None
    return _group_role(conn, user_id, area_id)


def require_role(conn: sqlite3.Connection, workspace_id: str, user_id: str,
                 minimum: str = ROLE_VIEWER) -> str:
    role = effective_role(conn, workspace_id, user_id)
    if role is None or _ROLE_RANK.get(role, 0) < _ROLE_RANK[minimum]:
        raise AccessDenied(
            f"user {user_id} has no {minimum} grant on workspace {workspace_id}")
    return role


def accessible_workspace_ids(conn: sqlite3.Connection, user_id: str,
                             instance_id: str | None = None) -> list[str]:
    """Every workspace a user may read right now: owned / direct membership
    plus group-mapped areas. Grants are re-checked on every call — never
    trust a link or membership cached on a client."""
    params: list = [user_id, _now_iso()]
    sql = """SELECT DISTINCT w.id FROM workspaces w
             LEFT JOIN workspace_members wm
               ON wm.workspace_id = w.id AND wm.user_id = ?
               AND (wm.expires_at IS NULL OR wm.expires_at > ?)
             LEFT JOIN areas a ON a.id = w.area_id
             LEFT JOIN group_mappings gm ON gm.area_id = w.area_id
             LEFT JOIN user_groups ug
               ON ug.provider = gm.provider
               AND ug.group_external_id = gm.group_external_id
               AND ug.user_id = ?
             WHERE (wm.user_id IS NOT NULL OR ug.user_id IS NOT NULL)
               AND (a.kind != 'private' OR w.owner_user_id = ?)"""
    params.append(user_id)
    params.append(user_id)
    if instance_id is not None:
        sql += " AND a.instance_id = ?"
        params.append(instance_id)
    return [r[0] for r in conn.execute(sql, params).fetchall()]


# ── Links: share / copy / transfer / sync by reference ─────────────

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_link(conn: sqlite3.Connection, *, workspace_id: str, role: str = ROLE_VIEWER,
                created_by: str, expires_at: str | None = None,
                max_uses: int | None = None) -> tuple[str, str]:
    """Create a share link. Returns ``(token, link_id)``. Only the hash is
    stored. Links from a private workspace are invalid by construction."""
    if role not in ROLES:
        raise ValueError(f"unknown role: {role}")
    area_id = workspace_area(conn, workspace_id)
    if area_id is None:
        raise ValueError(f"unknown workspace: {workspace_id}")
    if area_kind(conn, area_id) == AREA_PRIVATE:
        raise InvalidArea("a private workspace cannot be shared by link")
    token = secrets.token_urlsafe(32)
    link_id = _new_id("link")
    conn.execute(
        "INSERT INTO workspace_links (id, workspace_id, token_hash, role, expires_at, max_uses, created_by)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (link_id, workspace_id, _hash_token(token), role, expires_at, max_uses, created_by),
    )
    log_audit(conn, created_by, "link.create", workspace_id, area_id, f"role={role}")
    conn.commit()
    return token, link_id


def resolve_link(conn: sqlite3.Connection, token: str) -> dict | None:
    """Resolve a token to its live grant, or ``None``. Consumes one use.
    A revoked or expired link resolves to nothing — immediately."""
    row = conn.execute(
        "SELECT id, workspace_id, role, expires_at, max_uses, uses, revoked_at"
        " FROM workspace_links WHERE token_hash = ?",
        (_hash_token(token),),
    ).fetchone()
    if row is None or row["revoked_at"]:
        return None
    now = _now_iso()
    if row["expires_at"] and row["expires_at"] <= now:
        return None
    if row["max_uses"] is not None and row["uses"] >= row["max_uses"]:
        return None
    conn.execute(
        "UPDATE workspace_links SET uses = uses + 1 WHERE id = ?", (row["id"],)
    )
    conn.commit()
    return {"link_id": row["id"], "workspace_id": row["workspace_id"], "role": row["role"]}


def redeem_link(conn: sqlite3.Connection, *, token: str, user_id: str) -> str:
    """Turn a live link into a membership for ``user_id``. Returns the
    workspace id. The grant lives in the database, not in the token."""
    grant = resolve_link(conn, token)
    if grant is None:
        raise AccessDenied("link is invalid, expired, revoked or exhausted")
    add_member(conn, workspace_id=grant["workspace_id"], user_id=user_id,
               role=grant["role"], via="link", granted_by="link:" + grant["link_id"])
    return grant["workspace_id"]


def revoke_link(conn: sqlite3.Connection, *, link_id: str, actor_user_id: str = "") -> None:
    """Revoke a link. The token stops resolving immediately, and any
    membership granted through this link is removed too — revocation
    cuts access, it doesn't just stop new redemptions."""
    row = conn.execute(
        "SELECT workspace_id FROM workspace_links WHERE id = ?", (link_id,)
    ).fetchone()
    conn.execute(
        "UPDATE workspace_links SET revoked_at = ? WHERE id = ?",
        (_now_iso(), link_id),
    )
    if row:
        conn.execute(
            "DELETE FROM workspace_members WHERE workspace_id = ?"
            " AND via = 'link' AND granted_by = ?",
            (row[0], "link:" + link_id),
        )
        log_audit(conn, actor_user_id, "link.revoke", row[0], "", link_id)
    conn.commit()


def transfer_workspace(conn: sqlite3.Connection, *, workspace_id: str,
                       new_area_id: str, actor_user_id: str) -> None:
    """Move a workspace to another area. Memories keep their ids; links
    created under the old area are invalidated (policy: transfer breaks
    old grants — the new owner re-issues them)."""
    old_area = workspace_area(conn, workspace_id)
    if old_area is None:
        raise ValueError(f"unknown workspace: {workspace_id}")
    if area_kind(conn, new_area_id) == AREA_PRIVATE:
        # A transferred workspace lands in a private area only if the
        # actor owns it and no other member exists.
        members = conn.execute(
            "SELECT COUNT(*) FROM workspace_members WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchone()[0]
        owner = conn.execute(
            "SELECT owner_user_id FROM workspaces WHERE id = ?", (workspace_id,)
        ).fetchone()[0]
        if members > 1 or owner != actor_user_id:
            raise InvalidArea("cannot move a shared workspace into a private area")
    conn.execute(
        "UPDATE workspaces SET area_id = ? WHERE id = ?", (new_area_id, workspace_id)
    )
    conn.execute(
        "UPDATE workspace_links SET revoked_at = ? WHERE workspace_id = ? AND revoked_at IS NULL",
        (_now_iso(), workspace_id),
    )
    log_audit(conn, actor_user_id, "workspace.transfer", workspace_id, new_area_id,
              f"from {old_area}")
    conn.commit()


def mirror_workspace_by_link(conn: sqlite3.Connection, *, source_workspace_id: str,
                             area_id: str, name: str, owner_user_id: str) -> str:
    """Copy a workspace **by reference**: the new workspace holds only
    ``(memory_id)`` pointers to the origin rows. No memory content is
    duplicated — ``SELECT COUNT(*) FROM memories`` is unchanged."""
    mirror_id = create_workspace(conn, area_id=area_id, name=name,
                                 owner_user_id=owner_user_id)
    rows = conn.execute(
        "SELECT id FROM memories WHERE workspace_id = ?", (source_workspace_id,)
    ).fetchall()
    conn.executemany(
        "INSERT OR IGNORE INTO workspace_refs (workspace_id, source_workspace_id, memory_id)"
        " VALUES (?, ?, ?)",
        [(mirror_id, source_workspace_id, r[0]) for r in rows],
    )
    log_audit(conn, owner_user_id, "workspace.mirror", mirror_id, area_id,
              f"source={source_workspace_id} refs={len(rows)}")
    conn.commit()
    return mirror_id


def resolve_reference(conn: sqlite3.Connection, workspace_id: str,
                      memory_id: str) -> dict | None:
    """Read a memory through a mirror reference. Returns the origin row
    only while the mirror still references it — no local copy exists."""
    row = conn.execute(
        """SELECT m.* FROM workspace_refs r
           JOIN memories m ON m.id = r.memory_id
           WHERE r.workspace_id = ? AND r.memory_id = ?""",
        (workspace_id, memory_id),
    ).fetchone()
    return dict(row) if row else None


def adopt_legacy_memories(conn: sqlite3.Connection,
                          owner_user_id: str = DEFAULT_USER_ID) -> int:
    """Adopt pre-multiuser rows into real workspaces of the default
    private area (one workspace per legacy ``workspace`` string).

    Returns the number of rows adopted. Rows already carrying a
    ``workspace_id`` are untouched. Called once at hub startup; safe
    to call again (it only touches rows with ``workspace_id IS NULL``).
    """
    rows = conn.execute(
        "SELECT DISTINCT workspace FROM memories WHERE workspace_id IS NULL"
    ).fetchall()
    adopted = 0
    for (name,) in rows:
        ws_name = (name or "").strip() or "default"
        existing = conn.execute(
            "SELECT id FROM workspaces WHERE area_id = ? AND name = ?",
            (DEFAULT_AREA_ID, ws_name),
        ).fetchone()
        if existing:
            workspace_id = existing[0]
        else:
            workspace_id = create_workspace(
                conn, area_id=DEFAULT_AREA_ID, name=ws_name,
                owner_user_id=owner_user_id)
        cur = conn.execute(
            "UPDATE memories SET workspace_id = ?, area_id = ?, owner_user_id = ?"
            " WHERE workspace_id IS NULL AND workspace IS ?",
            (workspace_id, DEFAULT_AREA_ID, owner_user_id, name),
        )
        adopted += cur.rowcount
    if adopted:
        conn.commit()
    return adopted


# ── Node ↔ user binding ─────────────────────────────────────────────

def bind_node(conn: sqlite3.Connection, *, instance_id: str, node_id: str,
              user_id: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO node_users (instance_id, node_id, user_id) VALUES (?, ?, ?)",
        (instance_id, node_id, user_id),
    )
    conn.commit()


def user_for_node(conn: sqlite3.Connection, *, instance_id: str,
                  node_id: str) -> str | None:
    row = conn.execute(
        "SELECT user_id FROM node_users WHERE instance_id = ? AND node_id = ?",
        (instance_id, node_id),
    ).fetchone()
    return row[0] if row else None


# ── Access scope for queries ────────────────────────────────────────

@dataclass
class AccessScope:
    """What one caller may read. ``allowed_workspace_ids=None`` means
    "legacy single-user database — no scoping applied" (local peer DBs).
    On the hub, callers must always pass an explicit (possibly empty)
    list: an empty list reads nothing."""

    user_id: str = DEFAULT_USER_ID
    instance_id: str = DEFAULT_INSTANCE_ID
    allowed_workspace_ids: list[str] | None = None
    # Set when the caller authenticated as a node without a user binding:
    # legacy peers see only the default instance's default-area content.
    legacy_node_id: str = ""
    denied_workspace_ids: set[str] = field(default_factory=set)

    def sql_filter(self, alias: str = "m") -> tuple[str, list]:
        if self.allowed_workspace_ids is None:
            return "", []
        if not self.allowed_workspace_ids:
            return "1 = 0", []
        placeholders = ",".join("?" for _ in self.allowed_workspace_ids)
        return f"{alias}.workspace_id IN ({placeholders})", list(self.allowed_workspace_ids)


def scope_for_user(conn: sqlite3.Connection, user_id: str,
                   instance_id: str = DEFAULT_INSTANCE_ID) -> AccessScope:
    return AccessScope(
        user_id=user_id,
        instance_id=instance_id,
        allowed_workspace_ids=accessible_workspace_ids(conn, user_id, instance_id),
    )


def scope_for_node(conn: sqlite3.Connection, node_id: str,
                   instance_id: str = DEFAULT_INSTANCE_ID) -> AccessScope:
    """Legacy peers authenticate by node only. A bound node resolves to
    its user; an unbound node gets the default user (migration path —
    the hub's pre-multiuser content lives in the default area)."""
    user_id = user_for_node(conn, instance_id=instance_id, node_id=node_id)
    if user_id is None:
        if conn.execute("SELECT 1 FROM users WHERE id = ? AND auth_provider = ?",
                        (DEFAULT_USER_ID, AUTH_ENTRA_OIDC)).fetchone():
            raise AccessDenied("Peer requires an explicit user binding")
        user_id = DEFAULT_USER_ID
    if not conn.execute("SELECT 1 FROM users WHERE id = ? AND disabled_at IS NULL",
                        (user_id,)).fetchone():
        raise AccessDenied("Peer account is unavailable")
    scope = scope_for_user(conn, user_id, instance_id)
    scope.legacy_node_id = node_id
    scope.denied_workspace_ids = {
        row[0] for row in conn.execute(
            """SELECT workspace_id FROM peer_workspace_permissions
               WHERE instance_id = ? AND node_id = ? AND user_id = ? AND allowed = 0""",
            (instance_id, node_id, user_id),
        )
    }
    scope.allowed_workspace_ids = [
        workspace_id for workspace_id in scope.allowed_workspace_ids
        if workspace_id not in scope.denied_workspace_ids
    ]
    return scope
