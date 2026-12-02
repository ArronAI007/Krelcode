"""Delegation grant verification and authority narrowing."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol

from .agent_authority import AuthorityEnvelope
from .delegation import DelegationContract


class DelegationGrantStatus(str, Enum):
    ACTIVE = "active"
    REVOKED = "revoked"
    EXPIRED = "expired"


@dataclass(frozen=True)
class DelegationGrant:
    grant_id: str
    delegation_id: str
    contract_hash: str
    issuer_principal_id: str
    issuer_tenant_id: str
    subject_principal_id: str
    subject_tenant_id: str
    audience: str = ""
    issued_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    revoked_at: Optional[float] = None
    authority_digest: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "grant_id",
            "delegation_id",
            "contract_hash",
            "issuer_principal_id",
            "issuer_tenant_id",
            "subject_principal_id",
            "subject_tenant_id",
            "audience",
            "authority_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if (
            not self.grant_id
            or not self.delegation_id
            or not self.contract_hash
            or not self.issuer_principal_id
            or not self.issuer_tenant_id
        ):
            raise ValueError(
                "DelegationGrant 缺少 grant/delegation/issuer 字段")
        object.__setattr__(
            self, "issued_at", max(0.0, float(self.issued_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        if self.revoked_at is not None:
            object.__setattr__(
                self, "revoked_at", float(self.revoked_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def status(self, *, now: Optional[float] = None) -> DelegationGrantStatus:
        current = time.time() if now is None else float(now)
        if self.revoked_at is not None:
            return DelegationGrantStatus.REVOKED
        if self.expires_at > 0 and current >= self.expires_at:
            return DelegationGrantStatus.EXPIRED
        return DelegationGrantStatus.ACTIVE

    def to_dict(self) -> dict[str, object]:
        return {
            "grant_id": self.grant_id,
            "delegation_id": self.delegation_id,
            "contract_hash": self.contract_hash,
            "issuer_principal_id": self.issuer_principal_id,
            "issuer_tenant_id": self.issuer_tenant_id,
            "subject_principal_id": self.subject_principal_id,
            "subject_tenant_id": self.subject_tenant_id,
            "audience": self.audience,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "revoked_at": self.revoked_at,
            "authority_digest": self.authority_digest,
            "status": self.status().value,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "DelegationGrant":
        metadata = raw.get("metadata")
        return cls(
            grant_id=str(raw.get("grant_id") or ""),
            delegation_id=str(raw.get("delegation_id") or ""),
            contract_hash=str(raw.get("contract_hash") or ""),
            issuer_principal_id=str(
                raw.get("issuer_principal_id") or ""),
            issuer_tenant_id=str(raw.get("issuer_tenant_id") or ""),
            subject_principal_id=str(
                raw.get("subject_principal_id") or ""),
            subject_tenant_id=str(raw.get("subject_tenant_id") or ""),
            audience=str(raw.get("audience") or ""),
            issued_at=float(str(raw.get("issued_at") or 0.0)),
            expires_at=float(str(raw.get("expires_at") or 0.0)),
            revoked_at=(
                float(str(raw.get("revoked_at")))
                if raw.get("revoked_at") is not None else None
            ),
            authority_digest=str(raw.get("authority_digest") or ""),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class DelegationVerification:
    valid: bool
    reasons: tuple[str, ...] = ()
    status: DelegationGrantStatus | str = DelegationGrantStatus.ACTIVE
    effective_authority: Optional[AuthorityEnvelope] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "valid", bool(self.valid))
        object.__setattr__(
            self,
            "reasons",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.reasons
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "status", DelegationGrantStatus(self.status))

    def to_dict(self) -> dict[str, object]:
        return {
            "valid": self.valid,
            "reasons": list(self.reasons),
            "status": DelegationGrantStatus(self.status).value,
            "effective_authority": (
                _authority_payload(self.effective_authority)
                if self.effective_authority is not None else None
            ),
        }


class DelegationGrantStorePort(Protocol):
    def put(self, grant: DelegationGrant) -> DelegationGrant: ...

    def get(self, grant_id: str) -> DelegationGrant | None: ...

    def for_contract(self, delegation_id: str) -> DelegationGrant | None: ...

    def revoke(self, grant_id: str, *, revoked_at: float) -> bool: ...


def issue_delegation_grant(
    contract: DelegationContract,
    *,
    issuer_principal_id: str,
    issuer_tenant_id: str,
    subject_principal_id: str = "",
    subject_tenant_id: str = "",
    audience: str = "",
    ttl_seconds: float = 3600.0,
    authority: Optional[AuthorityEnvelope] = None,
    now: Optional[float] = None,
) -> DelegationGrant:
    issued_at = time.time() if now is None else float(now)
    grant_id = "delegation-grant-" + hashlib.sha256(
        f"{contract.delegation_id}:{issuer_principal_id}:"
        f"{issued_at}".encode("utf-8")
    ).hexdigest()[:16]
    return DelegationGrant(
        grant_id=grant_id,
        delegation_id=contract.delegation_id,
        contract_hash=contract.contract_hash,
        issuer_principal_id=issuer_principal_id,
        issuer_tenant_id=issuer_tenant_id,
        subject_principal_id=subject_principal_id or issuer_principal_id,
        subject_tenant_id=subject_tenant_id or issuer_tenant_id,
        audience=audience,
        issued_at=issued_at,
        expires_at=issued_at + max(1.0, float(ttl_seconds)),
        authority_digest=(
            authority_digest(authority) if authority is not None else ""
        ),
    )


def verify_delegation_contract(
    contract: DelegationContract,
    grant: DelegationGrant,
    *,
    parent_authority: Optional[AuthorityEnvelope] = None,
    requested_authority: Optional[AuthorityEnvelope] = None,
    expected_audience: str = "",
    now: Optional[float] = None,
) -> DelegationVerification:
    reasons: list[str] = []
    current = time.time() if now is None else float(now)
    status = grant.status(now=current)
    if status is not DelegationGrantStatus.ACTIVE:
        reasons.append(f"delegation grant status={status.value}")
    if grant.delegation_id != contract.delegation_id:
        reasons.append("delegation id 不匹配")
    if grant.contract_hash != contract.contract_hash:
        reasons.append("delegation contract hash 不匹配")
    if expected_audience and grant.audience != expected_audience:
        reasons.append("delegation audience 不匹配")
    if (
        requested_authority is not None
        and grant.authority_digest
        and grant.authority_digest != authority_digest(requested_authority)
    ):
        reasons.append("delegation authority digest 不匹配")
    if (
        contract.parent.parent_task_id
        and not grant.issuer_principal_id
    ):
        reasons.append("delegation grant 缺少 issuer")
    effective: Optional[AuthorityEnvelope] = None
    if requested_authority is not None:
        if parent_authority is None:
            reasons.append("缺少父权限，无法证明委托范围收窄")
        else:
            effective, excess = narrow_authority(
                parent_authority, requested_authority)
            reasons.extend(excess)
    return DelegationVerification(
        valid=not reasons,
        reasons=tuple(reasons),
        status=status,
        effective_authority=effective,
    )


def narrow_authority(
    parent: AuthorityEnvelope,
    requested: AuthorityEnvelope,
) -> tuple[AuthorityEnvelope, tuple[str, ...]]:
    excess: list[str] = []
    systems = _narrow_values(
        parent.allowed_systems,
        requested.allowed_systems,
        "system",
        excess,
    )
    tools = _narrow_optional(
        parent.allowed_tools,
        requested.allowed_tools,
        "tool",
        excess,
    )
    servers = _narrow_optional(
        parent.allowed_mcp_servers,
        requested.allowed_mcp_servers,
        "MCP server",
        excess,
    )
    domains = _narrow_values(
        parent.allowed_domains,
        requested.allowed_domains,
        "domain",
        excess,
    )
    read_paths = _narrow_values(
        parent.allowed_read_paths,
        requested.allowed_read_paths,
        "read path",
        excess,
    )
    write_paths = _narrow_values(
        parent.allowed_write_paths,
        requested.allowed_write_paths,
        "write path",
        excess,
    )
    if requested.network_allowed and not parent.network_allowed:
        excess.append("network")
    effective = AuthorityEnvelope(
        allowed_systems=systems,
        denied_systems=tuple(dict.fromkeys(
            (*parent.denied_systems, *requested.denied_systems))),
        allowed_tools=tools,
        denied_tools=tuple(dict.fromkeys(
            (*parent.denied_tools, *requested.denied_tools))),
        allowed_mcp_servers=servers,
        denied_mcp_servers=tuple(dict.fromkeys(
            (*parent.denied_mcp_servers, *requested.denied_mcp_servers))),
        network_allowed=bool(
            parent.network_allowed and requested.network_allowed),
        allowed_domains=domains,
        write_scope=requested.write_scope,
        allowed_read_paths=read_paths,
        allowed_write_paths=write_paths,
        denied_paths=tuple(dict.fromkeys(
            (*parent.denied_paths, *requested.denied_paths))),
        approval_rules=requested.approval_rules,
        metadata={
            "delegated": True,
            "parent_authority_digest": authority_digest(parent),
        },
    )
    return effective, tuple(excess)


def authority_digest(authority: AuthorityEnvelope) -> str:
    return hashlib.sha256(json.dumps(
        _authority_payload(authority),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _narrow_optional(
    parent: Optional[tuple[str, ...]],
    requested: Optional[tuple[str, ...]],
    label: str,
    excess: list[str],
) -> Optional[tuple[str, ...]]:
    if requested is None:
        return parent
    if parent is None:
        return requested
    output = tuple(
        item for item in requested
        if any(_pattern_subset(item, allowed) for allowed in parent)
    )
    excess.extend(
        f"{label}超出父权限: {item}"
        for item in requested if item not in output
    )
    return output


def _narrow_values(
    parent: tuple[str, ...],
    requested: tuple[str, ...],
    label: str,
    excess: list[str],
) -> tuple[str, ...]:
    if not requested:
        return parent
    if not parent:
        return requested
    output = tuple(
        item for item in requested
        if any(_pattern_subset(item, allowed) for allowed in parent)
    )
    excess.extend(
        f"{label}超出父权限: {item}"
        for item in requested if item not in output
    )
    return output


def _pattern_subset(requested: str, parent: str) -> bool:
    if parent in {"*", requested}:
        return True
    if requested == "*" or any(char in requested for char in "*?["):
        return False
    return fnmatch.fnmatchcase(requested, parent)


def _authority_payload(
    authority: AuthorityEnvelope,
) -> dict[str, object]:
    return {
        "allowed_systems": list(authority.allowed_systems),
        "denied_systems": list(authority.denied_systems),
        "allowed_tools": (
            list(authority.allowed_tools)
            if authority.allowed_tools is not None else None
        ),
        "denied_tools": list(authority.denied_tools),
        "allowed_mcp_servers": (
            list(authority.allowed_mcp_servers)
            if authority.allowed_mcp_servers is not None else None
        ),
        "denied_mcp_servers": list(authority.denied_mcp_servers),
        "network_allowed": authority.network_allowed,
        "allowed_domains": list(authority.allowed_domains),
        "write_scope": authority.write_scope,
        "allowed_read_paths": list(authority.allowed_read_paths),
        "allowed_write_paths": list(authority.allowed_write_paths),
        "denied_paths": list(authority.denied_paths),
    }


__all__ = [
    "DelegationGrant",
    "DelegationGrantStorePort",
    "DelegationGrantStatus",
    "DelegationVerification",
    "authority_digest",
    "issue_delegation_grant",
    "narrow_authority",
    "verify_delegation_contract",
]
