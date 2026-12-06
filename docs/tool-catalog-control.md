# Tool Catalog Control Plane

团队控制面通过 `krelcode.tools.catalog_control.ToolCatalogControlPlane` 管理工具目录，
它不是模型工具，不会出现在 provider tools list 中。

```python
from krelcode.tools.catalog_control import ToolCatalogControlPlane

control = ToolCatalogControlPlane(
    loop.registry,
    trust_store=loop.dependencies.tool_definition_trust,
    profile="team",
    loaded_tools=loop.tool_profile or (),
    policy_path=".krelcode/tool-policy.json",
)
snapshot = control.snapshot()
control.trust("read_file", approved_by="security-team")
control.revoke("plugin__demo__exec")
```

快照包含：

- profile / packs / loaded tools
- catalog version 和 digest
- 每个工具的 source/version/fingerprint/read_only/tier
- trust status

团队硬策略来自 `[tools] allowlist` / `denylist`，支持 glob，并在构建 registry 时移除
不在允许列表中的工具；profile 只决定初始加载面，不删除完整目录。

控制面策略是可选的原子 JSON 持久化文件（`policy_path`）：profile、packs、allowlist、
denylist 在 `set_*` 后立即落盘，下一次构造控制面时恢复。它不写入模型上下文，也不注册
为模型工具。

## Daemon tenant control plane

The daemon exposes tenant-scoped control RPCs over its existing JSON transport:

```text
control.tenant.create   instance admin only; returns a one-time tenant token
control.tenant.list     instance admin only
control.tenant.disable  instance admin only
control.tenant.rotate   instance admin only; old token invalid immediately
control.tenant.audit    instance admin only; content-light control audit
control.tools.policy.get  viewer/member/admin for own tenant
control.tools.policy.set  member/admin for own tenant
control.tools.snapshot   tenant-scoped catalog + trust status
control.tools.trust      member/admin; approve one definition
control.tools.revoke     member/admin; revoke one definition
```

The daemon instance token remains the instance-admin credential. Tenant tokens are
stored as SHA-256 hashes in `.krelcode/daemon/tenants.json`; policy is stored in the
same registry and is scoped by tenant. A tenant member cannot read or write another
tenant's policy, and a tenant admin cannot create/disable tenants.

This is a control-plane tenancy boundary. Workspace/task execution isolation is
owned by the daemon runtime factory and must be configured separately; do not treat
a tenant policy as a filesystem/process sandbox.

Tenant creation, rotation, disable and policy changes are recorded in the
tenant store audit list (bounded, content-light). Tokens are rotated explicitly;
the old token stops authenticating immediately.

## Tenant policy in the daemon execution path

The daemon agent service keeps one runtime per tenant. Before a runtime factory
is called, the tenant's tool policy is merged into the runtime config:

```text
config["tools"].profile
config["tools"].packs
config["tools"].allowlist
config["tools"].denylist
```

The request carries `tenant_id`, so the factory can additionally apply tenant
workspace/sandbox isolation. Tool policy is applied by the normal `ToolProfile`
and `apply_catalog_policy` path during composition.

The runtime cache is keyed by tenant; event persistence is subscribed per tenant
so one tenant's subagent events do not update another tenant's handles.

## Tenant job, sandbox and credential isolation

Each tenant has an independent workspace and daemon job plane:

```text
tenant workspace
  .krelcode/daemon/jobs
  tenant ShellJobManager
  tenant JobRecordStore
```

Tenant `job.*` RPCs use that tenant's manager/store; the daemon-global job list is
not visible to a tenant.

Tenant sandbox overrides (`sandbox.backend`, `sandbox.network`, `no_sandbox`) are
carried by the tenant runtime request and by tenant job starts. Credential
references are resolved with the tenant prefix:

```text
KRELCODE_TENANT_<TENANT_ID>_<SECRET_REFERENCE>
```

This prevents an unprefixed host secret from being silently reused by a tenant.
The runtime factory remains responsible for enforcing host/container isolation.

Tenant agent records and durable sidechains are also scoped by tenant workspace:
`agent.list/feed/wait` cannot read another tenant's durable records. Policy
changes invalidate the cached tenant runtime, so the next task/agent call rebuilds
with the new profile. Legacy tenant records without a credential prefix are
migrated to `KRELCODE_TENANT_<ID>_` at load time and never fall back to unprefixed
host secrets.

## Web UI against a multi-tenant daemon

`bootstrap.composition.webui.build_daemon_webui_service` can host the same Web
control panel against one daemon tenant token:

```python
from krelcode.bootstrap.composition.webui import build_daemon_webui_service
from krelcode.webui.service import WebUIOptions

service = build_daemon_webui_service(
    workspace_root,
    WebUIOptions(enabled=True, host="127.0.0.1", port=8765),
    tenant_token=tenant_token,
)
service.start()
```

The adapter `DaemonToolControlClient` maps the Web port to daemon RPC:

```text
tools.snapshot
tools.policy.get
tools.policy.set
tools.trust
tools.revoke
```

The browser never receives the daemon instance token. The Web UI's existing
loopback/token/same-origin protection remains the local frontend boundary.

## Multi-tenant Web selector

`TenantControlDirectory` keeps tenant tokens server-side in
`.krelcode/daemon/webui-tenant-tokens.json` (mode `0600`). The browser receives
only tenant ids/names; `tenant_id` is sent as a query parameter for control API
calls.

Admin Web UI endpoints (protected by the same local Web token and same-origin
checks as the rest of the dashboard):

```text
GET  /api/v1/control/tenants
POST /api/v1/control/tenants
POST /api/v1/control/tenants/{id}/rotate
```

Create/rotate responses may include the one-time tenant token for the local
operator; tenant list responses never include tokens.

## Web roles and control audit

The local Web UI accepts role tokens through the same authenticated token
mechanism used by the dashboard:

```text
viewer    read tenant catalog/policy
operator  + policy edits, trust/revoke
admin     + tenant create/rotate/list/audit
```

`LocalRoleAuthenticator` is the default provider; an SSO adapter can implement
the same `role_for(token)` port. Admin-only Web endpoints are:
`GET/POST /api/v1/control/tenants`, tenant rotate, and
`GET /api/v1/control/audit`.

The Tools panel includes tenant selection, tenant creation, token rotation and a
bounded control-plane audit view. Tenant tokens remain in the server-side
`TenantTokenStore`; list APIs never expose them.

### OIDC / SAML role adapters

`OIDCAuthenticator` accepts issuer/audience and either an HS256 secret or an
injected JWT verifier (production verifier should validate IdP JWKS signatures).
It validates `exp`, `nbf`, `iss`, `aud` and maps `roles`/configured claims to
`viewer/operator/admin`.

`SAMLAuthenticator` requires an injected assertion verifier that performs XML
signature validation; unverified assertions are rejected. Both adapters implement
the same `role_for(token)` port as the local role tokens.

Role tokens can be loaded from the 0600 `[webui].role_tokens_path` JSON file.
The control audit is also appended to `.krelcode/daemon/control-audit.jsonl`
(bounded to 10k entries), exposed through `control.tenant.audit`, and downloadable
as JSONL at `GET /api/v1/control/audit/export` (admin only).

Concrete OIDC/SAML helpers live in `webui/oidc.py` and `webui/saml.py`:
`OIDCJWKSVerifier` fetches/caches JWKS and verifies RS256 via optional
`cryptography`; `SignXmlSAMLVerifier` delegates XML signature verification to
optional `signxml`/`lxml`. Both fail closed when the optional dependency is
missing. Role tokens can be rotated by an admin from the Tools panel; the new
token is shown once and persisted to `[webui].role_tokens_path`.
