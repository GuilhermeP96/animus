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

**Permissões de workspace** lists both bound peers and connectors. A peer
inherits its account's workspace access until the owner revokes a workspace
for that node. The restriction applies to reads and writes, belongs to the
node and account binding, and can be restored within the account's current
access. A push containing a restricted workspace is rejected as a whole so
older peers keep every unacknowledged memory in their local queue.

### Proposed work environments

A work environment is a named root for peers under a selected account.
Copying settings from an existing peer would copy its routing parameters and
canonical workspace IDs into the new environment. Credentials, memberships,
memory records and sync cursors remain tied to their original owners.

Several environments may reference the same workspace ID. Keep the peer's
effective access as the intersection of the workspace memberships of its
account and the workspaces selected for its environment. Apply this rule to
reads and writes. Before routing writes, resolve each source workspace to
the explicit target and require editor access there. Keep unmatched local
records pending so an environment change cannot publish another workspace's
backlog or mark it as synced. Existing peers derive their scope from their
account until an environment is explicitly assigned.

## Sharing by link (reference, no duplication)

`create_link` returns `(token, link_id)`; only the token hash is
stored. `redeem_link` turns a live link into a membership. `revoke_link`
makes the token stop resolving **and** removes memberships granted
through that link — revocation cuts access immediately.

`transfer_workspace` moves a workspace to another area (same id, no
copy; old links are invalidated). `mirror_workspace_by_link` creates a
second workspace that references the origin memories by id
(`workspace_refs`) — `SELECT COUNT(*) FROM memories` is unchanged.

## Curated roots and tool aliases

Run `animus workspace init PATH --name NAME` on the peer to register the
actual root in `.animus/workspace.json`. The model supplies the curated
name and Animus generates the stable ID. Tools keep their original labels
as source aliases. Peers collecting from the same curated root use the
same identity within their authorized area. Keep a copy of the marker when
moving that workspace. Create a new marker for a distinct project.

The **Workspaces** page lists observed aliases by peer and tool. Confirm an
alias to let label-only records from that source use the curated workspace.
Root forms such as `x:`, `X` and `x--` compare as the same alias key within
that source. An alias observed for two different IDs is ambiguous and
requires using the actual root.

Use `animus workspace fingerprint PATH` to compare directory structure
and file content. It returns an aggregate SHA-256 and file count and
ignores Git and Animus metadata, virtual environments and tool caches. A matching
fingerprint alone does not establish that two projects are the same.
`animus workspace reconcile PATH` previews only local records from the
current peer that can be traced to a registered root. Use `--apply` to
update those local labels. It retains memory IDs and sync state and does not
move historical records already assigned to a Hub workspace.

## Identity

- **Entra ID (Microsoft)** — the default Hub accepts its configured Entra
  owner through OIDC authorization code with PKCE, state and nonce. Use
  a single-tenant web registration with HTTPS redirect
  `/login/entra/callback`. Configure `ANIMUS_ENTRA_TENANT_ID`,
  `ANIMUS_ENTRA_CLIENT_ID`, `ANIMUS_ENTRA_REDIRECT_URI`, and
  `ANIMUS_ENTRA_OWNER_OBJECT_ID`. Authenticate the web app with
  `ANIMUS_ENTRA_CLIENT_CERTIFICATE_FILE` and
  `ANIMUS_ENTRA_CLIENT_PRIVATE_KEY_FILE`, or `ANIMUS_ENTRA_CLIENT_SECRET`.
  Keep the key outside the repository. The owner is matched using the
  tenant ID and object ID. An email or alias is display information.
- The first owner sign-in keeps the internal legacy owner ID. It binds the
  currently enabled entries in the Hub's per-node registry to that owner,
  preserving explicit bindings. Peers keep their existing HMAC protocol.
  A new registered key requires an explicit user binding after the cutover.
- The owner can add tenant members by Entra object ID under **Conectores**.
  Registered members sign in to **Minha conta**, which lists their allowed
  workspaces. A member can enroll a peer after the owner assigns that device
  to the member. Administrative routes require an owner or local admin session.

### Sign in on a peer

Run `animus peer-login --hub https://animus.datano.com.br` in a peer build
that includes account enrollment. Sign in to Datano in the browser and
check the displayed Node ID before approving. The peer retrieves its
credential directly over HTTPS, verifies authenticated sync, then saves
the configuration. A device already running the daemon reloads this
configuration on the next service start. Existing Node IDs and the
licensing gate remain in force.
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

## Muse access

Register the connector as a separate Entra client and configure its
application ID as `ANIMUS_ENTRA_CONNECTOR_CLIENT_ID`. Expose the delegated
scope `Animus.Workspace.Read` on the Hub application and use version 2.0
access tokens. Configure the consumer with the tenant-specific Entra
authorization/token endpoints and the callback URI supplied by Muse.

After signing in as the owner, open `/admin/connectors`, select Muse or Dot
and the workspace, and enter the account email and an optional note. The table
lists existing permissions and allows per-workspace revocation. Granting one
workspace preserves the other grants. The owner can explicitly add all their
current workspaces in one operation. The connector calls
`POST /api/connectors/search` with a
delegated Bearer access token and a JSON body containing `query` and
an optional `limit` (1–20). The Hub rechecks active membership on each
call and intersects the approved workspace IDs with the current grants.
Workspaces created after the approval require a new approval. The client cannot
supply a workspace selector in the search request. A recipient must already
have access to the workspace in Animus. For other accounts, the Hub resolves
the address by exact mail or sign-in name in Microsoft Graph and checks the
active Entra object. The Hub app needs an existing Graph application permission
for this lookup, such as `User.Read.All`.

Search returns matching excerpts with memory IDs and workspace names.
`POST /api/connectors/fetch` reads the original text by `id`, requires the
same delegated token and workspace grant, and returns `next_offset` for long
memories. Send that value as `offset` until it is null.

For a private ChatGPT plugin, use Streamable HTTP at `/mcp/dot` and a
separate single-tenant Entra client in `ANIMUS_ENTRA_DOT_CLIENT_ID`.
Register the exact redirect URI shown in the ChatGPT plugin management page.
The plugin requests the Hub's delegated `Animus.Workspace.Read` scope.
Workspace grants are stored separately for each client. Assign the approved
workspace IDs explicitly and test `search` and `fetch` in the target Dot.

To enable connector memory sync, set `ANIMUS_CONNECTOR_WRITE_WORKSPACE_ID`
to the ID of the owner's private workspace and grant each OAuth client the
delegated `Animus.Workspace.Write` scope. Muse calls
`POST /api/connectors/sync` and Dot calls the MCP tool `sync_memory`.
Each request includes `external_id`, `expected_revision`, `title` and `text`.
Use revision zero for a new memory, then use the returned revision to edit
that same memory. Replaying the current content returns the saved ID and
revision. A stale update with different content returns a conflict.

Each OAuth client owns its own record for a given key. The Hub checks that
the user owns the workspace, has editor access, and selected that workspace
for the client. Connector memories enter the regular peer pull stream.
Peers on 0.10.5 or later apply edits by revision and preserve the original
Markdown. Older peers can receive newly created notes.

## What still needs real credentials

- Entra ID app registration (client id/secret, redirect URI) and a
  real Graph tenant to exercise group sync end to end.
- A real Linux AD (OpenLDAP / FreeIPA / SSSD / Samba) for integration
  tests — the connectors are implemented against `ldap3`/SSSD but
  only unit-tested with fakes.
- Per-instance secrets/registries in production (`ANIMUS_INSTANCE_*`).
