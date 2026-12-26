"""MCP enterprise transport, secret and caller-boundary tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from krelcode.contracts.gateway_request import GatewayContext, MCPGatewayRequest
from krelcode.scheduling.bootstrap.composition.gateways import install_enterprise_mcp_gateway
from krelcode.contracts.gateway_decision import GatewayDependencyMode
from krelcode.decision.enterprise.policy import EnterprisePolicy, PolicyViolation
from krelcode.scheduling.gateway.mcp_auth import MCPCallerAuthConfig, MCPCallerAuthError, MCPCallerTokenAuthenticator
from krelcode.scheduling.gateway.mcp_policy import MCPParameterPolicy
from krelcode.execution.mcp.http_connector import BytesHTTPResponse
from krelcode.execution.mcp.http_policy import MCPHTTPPolicy, MCPHTTPPolicyError
from krelcode.execution.mcp.secrets import MCPSecretConfigError
from krelcode.execution.mcp.sseparse import SSEEventParser, SSEParseLimitError
from krelcode.execution.mcp.streamable import StreamableHTTPTransport
from krelcode.execution.mcp.supervisor import config_from_spec
from krelcode.execution.mcp.transport import MCPError
from krelcode.execution.tools.registry import ToolRegistry


def test_enterprise_mcp_secret_refs_resolve_without_plaintext(monkeypatch):
    monkeypatch.setenv("MCP_TOKEN", "top-secret")
    monkeypatch.setenv("HTTPS_PROXY_URL", "http://127.0.0.1:18080")
    with pytest.raises(MCPSecretConfigError, match="secret://"):
        config_from_spec(
            "srv",
            {
                "url": "https://mcp.example/rpc",
                "headers": {"Authorization": "Bearer literal"},
            },
            require_secret_refs=True,
        )
    with pytest.raises(MCPSecretConfigError, match="oauth.client_secret"):
        config_from_spec(
            "oauth-srv",
            {
                "url": "https://mcp.example/rpc",
                "oauth": {"client_secret": "literal"},
            },
            require_secret_refs=True,
        )

    cfg = config_from_spec(
        "srv",
        {
            "url": "https://mcp.example/rpc",
            "headers": {"Authorization": "Bearer secret://env/MCP_TOKEN"},
            "egress": {
                "proxy_url": "secret://env/HTTPS_PROXY_URL",
                "allowed_domains": ["mcp.example"],
            },
        },
        require_secret_refs=True,
    )
    assert cfg is not None
    assert cfg.headers["Authorization"] == "Bearer top-secret"
    assert cfg.secret_references[0].reference == "MCP_TOKEN"
    assert "top-secret" not in repr(cfg)


def test_http_policy_requires_allowlisted_proxy_targets():
    with pytest.raises(MCPHTTPPolicyError, match="proxy_url"):
        MCPHTTPPolicy(require_proxy=True)
    policy = MCPHTTPPolicy(
        proxy_url="http://127.0.0.1:18080",
        allowed_domains=("*.example.com",),
        require_proxy=True,
    )
    assert policy.authorize_url("https://mcp.example.com/rpc") == (
        "mcp.example.com")
    with pytest.raises(MCPHTTPPolicyError, match="allowlist"):
        policy.authorize_url("https://attacker.invalid/rpc")
    with pytest.raises(MCPHTTPPolicyError, match="内嵌凭据"):
        policy.authorize_url("https://user:pass@mcp.example.com/rpc")


def test_sse_parser_and_streamable_response_are_bounded():
    parser = SSEEventParser(
        max_event_bytes=16,
        max_buffer_bytes=16,
        max_event_lines=2,
    )
    with pytest.raises(SSEParseLimitError):
        parser.feed("data: 01234567890123456789")

    class Connector:
        def request(self, method, url, headers, body, timeout):
            del method, url, headers, body, timeout
            return BytesHTTPResponse(
                status=200,
                headers={"content-type": "application/json"},
                body=b"x" * 32,
            )

        def close_stream(self):
            return None

    async def run() -> None:
        transport = StreamableHTTPTransport(
            "https://mcp.example/rpc",
            connector=Connector(),
            policy=MCPHTTPPolicy(max_response_bytes=16),
        )
        await transport.connect(lambda _msg: None, lambda _reason: None)
        with pytest.raises(MCPError, match="max_response_bytes"):
            await transport.send({"jsonrpc": "2.0", "id": 1, "method": "x"})

    asyncio.run(run())


def test_parameter_policy_denies_unlisted_tools_and_path_escape(
    tmp_path: Path,
):
    policy = MCPParameterPolicy.from_mapping(
        {"allowed_tools": ["srv__read"]},
        workspace_root=tmp_path,
    )
    read = MCPGatewayRequest(
        context=GatewayContext(request_id="r1"),
        server="srv",
        tool="srv__read",
        remote_tool="read",
        arguments={"path": "src/main.py"},
    )
    assert policy.rejection_reason(read) == ""
    assert "越出 workspace" in policy.rejection_reason(MCPGatewayRequest(
        context=GatewayContext(request_id="r2"),
        server="srv",
        tool="srv__read",
        remote_tool="read",
        arguments={"path": "../outside"},
    ))
    assert "高风险工具" in policy.rejection_reason(MCPGatewayRequest(
        context=GatewayContext(request_id="r3"),
        server="srv",
        tool="srv__delete",
        remote_tool="delete",
    ))
    assert "网络目标" in policy.rejection_reason(MCPGatewayRequest(
        context=GatewayContext(request_id="r4"),
        server="srv",
        tool="srv__read",
        remote_tool="read",
        arguments={"path": "src/main.py", "url": "https://example.com"},
    ))


def test_parameter_policy_applies_structured_operation_rules(
    tmp_path: Path,
):
    policy = MCPParameterPolicy.from_mapping(
        {
            "allowed_tools": ["srv__deploy"],
            "argument_rules": [
                {
                    "tool": "srv__deploy",
                    "field": "environment",
                    "allowed_values": ["dev", "staging"],
                    "required": True,
                },
                {
                    "tool": "srv__deploy",
                    "field": "options.force",
                    "denied_values": ["true"],
                },
            ],
        },
        workspace_root=tmp_path,
    )

    def request(arguments):
        return MCPGatewayRequest(
            context=GatewayContext(request_id="rule"),
            server="srv",
            tool="srv__deploy",
            remote_tool="deploy",
            arguments=arguments,
        )

    assert policy.rejection_reason(request({
        "environment": "staging",
        "options": {"force": "false"},
    })) == ""
    assert "不在允许值范围" in policy.rejection_reason(request({
        "environment": "production",
    }))
    assert "缺少必需字段" in policy.rejection_reason(request({}))
    assert "命中禁止值" in policy.rejection_reason(request({
        "environment": "staging",
        "options": {"force": "true"},
    }))


def test_enterprise_install_uses_strict_gateway_and_execution_lease(
    tmp_path: Path,
):
    class Supervisor:
        def __init__(self):
            self.clients = {}
            self.lease_requested = False

        def require_gateway_execution(self):
            self.lease_requested = True
            return {}

        def status(self):
            return ()

        async def authorize(self, name):
            del name

        def gateway_execution_token(self, name):
            del name
            return ""

    supervisor = Supervisor()
    loop = SimpleNamespace(
        registry=ToolRegistry(),
        # `install_mcp_gateway` 读取 provider 指标；假 loop 必须提供该属性。
        llm=SimpleNamespace(metrics=None),
        tool_context=SimpleNamespace(workspace_root=tmp_path),
        services=SimpleNamespace(
            core=SimpleNamespace(execution_runtime=None)),
        dependencies=SimpleNamespace(execution_runtime=None),
    )
    gateway = install_enterprise_mcp_gateway(
        loop,
        supervisor,
        EnterprisePolicy(
            enabled=True,
            organization="acme",
            allowed_tools=("srv__read",),
        ),
    )
    assert gateway.dependency_mode is GatewayDependencyMode.STRICT
    assert supervisor.lease_requested
    with pytest.raises(PolicyViolation, match="bridge adapter"):
        install_enterprise_mcp_gateway(
            loop,
            supervisor,
            EnterprisePolicy.from_mapping({
                "enabled": True,
                "organization": "acme",
                "mcp_gateway": {"bridge": {"enabled": True}},
            }),
        )


_ISSUER = "https://id.example.com"
_JWK = {
    "kty": "RSA",
    "kid": "test-key",
    "n": (
        "i7ut5knHjN5x9jvD_2nKJXXvsQK6ALgUKv8qN3gQzl2iT8mQN"
        "Fz4fP7cH3u3Xx0Yb80L5Vm3J0hV7T2E9mD3fK7Y4w7n5Q"
    ),
    "e": "AQAB",
}


def test_caller_token_checks_audience_scope_and_delegation():
    class Transport:
        async def get_json(self, url, *, headers=None):
            del headers
            assert url == "https://id.example.com/jwks"
            return {"keys": [_JWK]}

        async def post_form(self, url, data, *, headers=None):
            raise AssertionError((url, data, headers))

    token = _signed_token({
        "iss": _ISSUER,
        "aud": "mcp://srv",
        "sub": "user-1",
        "tenant_id": "tenant-1",
        "scope": "repo:read repo:write",
        "delegated_by": "task-service",
        "exp": int(time.time()) + 600,
    })
    authenticator = MCPCallerTokenAuthenticator(
        MCPCallerAuthConfig(
            issuer=_ISSUER,
            jwks_uri=f"{_ISSUER}/jwks",
            required_scopes={"srv:search": ("repo:read",)},
            allow_delegation=True,
            require_delegation=True,
        ),
        transport=Transport(),
    )
    request = MCPGatewayRequest(
        context=GatewayContext(
            request_id="r1",
            principal_id="user-1",
            tenant_id="tenant-1",
        ),
        server="srv",
        tool="srv__search",
        remote_tool="search",
        credential=token,
    )
    identity = asyncio.run(authenticator.authenticate(request))
    assert identity.principal_id == "user-1"
    assert identity.metadata["delegated_by"] == "task-service"

    with pytest.raises(MCPCallerAuthError, match="audience"):
        asyncio.run(authenticator.authenticate(MCPGatewayRequest(
            context=GatewayContext(request_id="r2"),
            server="other",
            tool="other__search",
            credential=token,
        )))


def _signed_token(claims: dict[str, object]) -> str:
    header = {"alg": "RS256", "kid": "test-key", "typ": "JWT"}
    head = _b64url(json.dumps(header, separators=(",", ":")).encode())
    body = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    message = f"{head}.{body}".encode()
    digest = hashlib.sha256(message).digest()
    tail = bytes.fromhex("3031300d060960864801650304020105000420") + digest
    key_size = (_N.bit_length() + 7) // 8
    encoded = b"\x00\x01" + b"\xff" * (key_size - len(tail) - 3) + b"\x00" + tail
    signature = pow(
        int.from_bytes(encoded, "big"), _D, _N).to_bytes(key_size, "big")
    return f"{head}.{body}.{_b64url(signature)}"


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


_N = int(
    "b64f5d68d3220fd789c0ed70013e07d89ca1b28aacfdc5cb369533cc87552bbd"
    "50364a04e4ec516b74cf510c38134fc93df2ba0501efdcafdb148cfeca31ae83"
    "bc59d19890a9bc0a4cd99de891cbed7eef7fd5e75a779844df938fba25150e21"
    "e2e33d092464509f906ef9d2b92ad49a4e7faaedaf3f0534ccbdbd391d3c204f",
    16,
)
_JWK["n"] = _b64url(_N.to_bytes((_N.bit_length() + 7) // 8, "big"))
_D = int(
    "6e3c9732e757d554734b614734b9196d7568a0d911b9717c6b48d4c57b9f988f"
    "248d6f3c7e6016eb6efa5cfb927cbae5e8bb7897c6900f5596975a9a4610bc80"
    "8d18e0e09f5c3685ffe94b0920d0da82f8c1eb0c33686fcc18653dcc49e7a7ef"
    "93f1870df524deaf669c5367a76ca971f9923db2ec279f0ae005bfa6c6a87dc1",
    16,
)
