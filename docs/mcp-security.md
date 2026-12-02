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

[[enterprise.mcp_gateway.argument_rules]]
tool = "srv__deploy"
field = "environment"
allowed_values = ["dev", "staging"]
required = true

[[enterprise.mcp_gateway.argument_rules]]
tool = "srv__deploy"
field = "options.force"
denied_values = ["true"]
```

Path arguments are resolved against the workspace and may not escape it.
Network URL arguments are rejected unless network use and the destination
domain are explicitly allowed. Structured argument rules can constrain nested
operation fields, required values and denied values. The service still
performs its own resource authorization.

## Protocol bridge

Protocol bridging is not enabled. The bridge policy is default-disabled and
currently declares only the prerequisites for a possible
`modern_to_legacy` adapter:

- `tools/list` and `tools/call` only;
- one-shot upstream handshake by default;
- explicit persistent-session TTL if session reuse is later enabled;
- no implicit support for Tasks, subscriptions or server requests;
- reverse `legacy_to_modern` bridging remains unsupported.

```toml
[enterprise.mcp_gateway.bridge]
enabled = false
direction = "modern_to_legacy"
capabilities = ["tools/list", "tools/call"]
session_mode = "one_shot"
authorization_mode = "upstream_managed"
forward_header_names = []
```

Even when a bridge policy is enabled, conformance reports
`not_implemented` until a bridge adapter is explicitly installed. Upstream
headers are rebuilt from protocol semantics. Cookies, authorization,
`Mcp-Session-Id`, `Last-Event-ID`, forwarding headers and internal routes are
never copied automatically.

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

## Egress enforcement evidence

An allowed-domain policy is not, by itself, proof that network access is
contained. Strict egress requires evidence that direct networking is blocked,
the proxy is the only route, DNS policy is enforced, redirects are rechecked
and an audit sink is available.

The local broker resolves every strict target and rejects private, loopback,
link-local, multicast, reserved and metadata addresses. Audit records retain
the grant, Task, tenant, URL, resolved addresses, redirect source and decision.
Without complete enforcement evidence the broker reports `advisory`, and in
strict mode issuance fails closed.

## Inbound HTTP gateway

Krelcode currently exposes the MCP gateway as an in-process policy boundary,
not an inbound HTTP service. Origin validation, ingress client authentication,
inbound `Content-Type`/`Accept` enforcement and listener limits must be added
with that service, rather than being inferred from the current outbound MCP
client checks.

Protocol observability is independent of that future HTTP boundary. Connected MCP
clients record outgoing requests/notifications and inbound server messages as a content-light
`MCPCallObservation`, classified as tool, control, retrieval, prompt or
notification traffic. The observation keeps server, method, transport,
negotiated protocol version, duration, result size/digest and error class.
`tools/call` remains a TOOL operation in the Agent trace; discovery, initialize,
capability and list operations do not inflate TOOL counts.

REST-to-MCP template adapters and content-risk detection are not enabled.
They can be added when a concrete integration requires them, but cannot
replace resource authorization, Sandbox policy or tool-result trust handling.
