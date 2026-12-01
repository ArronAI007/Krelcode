# MCP enterprise security boundary

Managed enterprise mode installs the MCP gateway with `STRICT` dependencies.
All MCP tool calls must carry the gateway execution lease; direct
`MCPClient.call_tool` calls fail closed. The gateway also re-evaluates the
managed tool policy at execution time.

## Gateway parameter policy

Enterprise MCP tools are deny-by-default. A tool must be explicitly listed in
the managed allowlist, and high-risk names that are not listed are rejected.

```toml
[enterprise]
enabled = true
organization = "acme"
allowed_tools = ["srv__read"]

[enterprise.mcp_gateway]
allowed_tools = ["srv__read"]
allowed_paths = ["src/*", "tests/*"]
denied_paths = [".env", "secrets/*"]
network_allowed = false
allowed_domains = []
```

Path arguments are resolved against the workspace and may not escape it.
Network URL arguments are rejected unless network use and the destination
domain are explicitly allowed. The service still performs its own resource
authorization.

## Caller token validation

When caller authentication is configured, the gateway validates a signed
RS256 JWT before authorization:

```toml
[enterprise.mcp_gateway.caller_auth]
issuer = "https://id.example.com"
jwks_uri = "https://id.example.com/jwks"
audience = "mcp://srv"
allow_delegation = true
require_delegation = true

[enterprise.mcp_gateway.caller_auth.required_scopes]
"srv:search" = ["repo:read"]
```

The validator checks issuer, audience, expiry, `nbf`, scopes, tenant, optional
delegation, and consistency with the runtime principal and tenant. A model
does not supply these claims.

## HTTP egress and limits

Enterprise MCP HTTP connections require a controlled egress proxy. Redirects
are not followed. Sensitive headers, OAuth tokens, client secrets and proxy
URLs must use SecretRefs. OAuth discovery/token endpoints also use the same
proxy and domain allowlist, so their hosts must be listed explicitly.

```toml
[mcp_servers.srv]
url = "https://mcp.example/rpc"
headers = { Authorization = "Bearer secret://env/MCP_TOKEN" }

[mcp_servers.srv.egress]
proxy_url = "secret://env/MCP_EGRESS_PROXY"
allowed_domains = ["mcp.example"]
require_proxy = true

[mcp_servers.srv.http_limits]
max_request_bytes = 8388608
max_response_bytes = 16777216
max_sse_event_bytes = 4194304
max_sse_buffer_bytes = 8388608
max_sse_event_lines = 100000
max_sse_parse_seconds = 300

[mcp_servers.srv.health_probe]
tool = "probe_ping"
read_only = true
ttl_seconds = 30
timeout_seconds = 5
```

`secret://env/NAME` and `env://NAME` resolve only the referenced environment
variable. Resolved values are added to the secret redactor and are omitted
from MCP status.

`health_probe.read_only = true` is a local assertion; the remote tool's
`readOnlyHint` must also be true. Either side failing prevents probe execution.

## Inbound HTTP gateway

Krelcode currently exposes the MCP gateway as an in-process policy boundary,
not an inbound HTTP service. Origin validation, ingress client authentication,
inbound `Content-Type`/`Accept` enforcement and listener limits must be added
with that service, rather than being inferred from the current outbound MCP
client checks.
