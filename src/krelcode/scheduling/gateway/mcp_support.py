"""Ports, errors and small helpers shared by the MCP gateway and its execution mixin."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence, Set
from typing import Protocol
from krelcode.contracts.gateway_decision import GatewayLayer
from krelcode.contracts.gateway_ports import TenantQuotaPort


class MCPGatewayError(RuntimeError):
    """Base error for MCP gateway execution."""


class _MCPClientPort(Protocol):
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        gateway_token: str = "",
    ) -> Mapping[str, object]: ...


class _MCPSupervisorPort(Protocol):
    @property
    def clients(self) -> Mapping[str, _MCPClientPort]: ...

    async def authorize(self, name: str) -> None: ...

    def status(self) -> Sequence[Mapping[str, object]]: ...

    def gateway_execution_token(self, name: str) -> str: ...


def _string_values(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if (
        isinstance(value, (Sequence, Set))
        and not isinstance(value, (bytes, bytearray, str))
    ):
        return tuple(str(item) for item in value if str(item))
    return ()


def _canonical_digest(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _execution_status_for_error(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}".lower()
    if any(token in text for token in (
        "timeout", "connection", "network", "transport",
    )):
        return "unknown"
    return "failed"


def _tool_entry_allows(value: object, tool: str) -> bool:
    if value is None or value == "*":
        return True
    if isinstance(value, str):
        return value == tool
    return tool in _string_values(value)


def _release_quota(
    quota: TenantQuotaPort,
    tenant_id: str,
) -> None:
    release = getattr(quota, "release", None)
    if not callable(release):
        return
    try:
        release(tenant_id, layer=GatewayLayer.MCP)
    except TypeError:
        release(tenant_id)


def _settle_quota(
    quota: TenantQuotaPort,
    tenant_id: str,
    reservation_id: str,
    *,
    tokens: int | None = None,
    cost_usd: float | None = None,
    usage_known: bool = True,
) -> None:
    settle = getattr(quota, "settle", None)
    if reservation_id and callable(settle):
        try:
            settle(
                reservation_id,
                tokens=tokens,
                cost_usd=cost_usd,
                usage_known=usage_known,
            )
            return
        except KeyError:
            pass
    _release_quota(quota, tenant_id)
