# Animus multi-user (0.10.0)

One hub server, several independent instances; each instance holds
tenants, users, areas and workspaces. Memories are always owned by a
workspace, and every hub read path enforces the caller's access scope.

## Model

- **Tenant** — one customer/organization (`tenants`, kind `personal` | `corporate`).
- **Instance** — one independent hub database + FTS index + peer
  registry + peer secret, under `<data_dir>/instances/<id>/`. The
  `default` instance is the legacy single hub database
  (`<data_dir>/animus.db`).
- **Area** — one of three kinds:
  - `private` — exactly one user, N workspaces. Never shared.
  - `user_shared` — N workspaces, M users (owner invites members).
  - `group_managed` — membership comes from directory groups
    (Entra ID or Linux AD); the hub never edits the group.
- **Workspace** — N per area; holds memories. A workspace in a
  `private` area accepts only its owner (enforced in `add_member`,
  links and groups alike).

## Routing

First match wins:

1. Path prefix `/i/<instance_id>/...` (stripped before routing).
2. Header `X-Animus-Instance: <instance_id>`.
3. `default`.

Peers send the prefix automatically when `instance_id` is set in
config (`AnimusPeer.sync_to_hub` / `pull_from_hub` /
`remote_search`). Per-instance peer secrets:
`ANIMUS_INSTANCE_<ID>_SECRET` (or a per-instance registry file
`ANIMUS_INSTANCE_<ID>_PEER_KEYS_FILE`).

## Access scope

`animus.multitenant.AccessScope` carries `allowed_workspace_ids`.
Hub endpoints (`/api/search`, `/api/sync/pull`, `/api/memories/recent`,
WebSocket `PULL`/`QUERY`) always pass the scope resolved by
`scope_for_node` (node → user binding, else the default user). An
empty list reads nothing; `None` means "legacy local database, no
scoping" and is only used on peers.

## Sharing by link (reference, no duplication)

`create_link` returns `(token, link_id)`; only the token hash is
stored. `redeem_link` turns a live link into a membership. `revoke_link`
makes the token stop resolving **and** removes memberships granted
through that link — revocation cuts access immediately.

`transfer_workspace` moves a workspace to another area (same id, no
copy; old links are invalidated). `mirror_workspace_by_link` creates a
second workspace that references the origin memories by id
(`workspace_refs`) — `SELECT COUNT(*) FROM memories` is unchanged.

## Identity

- **Entra ID (Microsoft)** — OIDC PKCE auth-code flow for the admin
  panel (`/login/entra`, callback `/login/entra/callback`), plus a
  device-code flow for MCP (`animus/server/oidc.py`,
  `animus/mcp/auth.py`). Group sync via Microsoft Graph
  (`memberOf` / delta). Configure `entra_tenant_id`,
  `entra_client_id`, `entra_client_secret`, `entra_redirect_uri`
  (single-tenant first; set tenant to `common` for multi-tenant).
- **Linux AD** — separate connectors in `animus/server/directory.py`:
  OpenLDAP, FreeIPA, SSSD+AD, Samba AD. Configure `directory_provider`,
  `ldap_url`, `ldap_bind_dn`, `ldap_bind_password`, `ldap_base_dn`.
  Group membership is re-synced every
  `directory_sync_interval_seconds` (default 900); `revoke_now`
  removes a user's grants immediately.

## Migration

On hub startup, `adopt_legacy_memories` files pre-multiuser rows into
real workspaces of the default private area (one workspace per legacy
`workspace` string). Safe to run again; it only touches rows with
`workspace_id IS NULL`.

## What still needs real credentials

- Entra ID app registration (client id/secret, redirect URI) and a
  real Graph tenant to exercise group sync end to end.
- A real Linux AD (OpenLDAP / FreeIPA / SSSD / Samba) for integration
  tests — the connectors are implemented against `ldap3`/SSSD but
  only unit-tested with fakes.
- Per-instance secrets/registries in production (`ANIMUS_INSTANCE_*`).
