"""Team identity, authority, trace and observability governance contracts."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Sequence

from .identity import RuntimeIdentity
from .principal import PrincipalVerificationSource, VerifiedPrincipal
from .trace import TraceContext


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


def _mapping(value: object) -> Mapping[str, object]:
    return MappingProxyType(
        dict(value) if isinstance(value, Mapping) else {})


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


class SubjectKind(str, Enum):
    PERSON = "person"
    SERVICE = "service"
    AGENT = "agent"
    EXECUTION = "execution"


@dataclass(frozen=True)
class SubjectRef:
    kind: SubjectKind | str
    subject_id: str
    tenant_id: str = ""
    agent_id: str = ""
    agent_version: str = ""
    execution_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", SubjectKind(self.kind))
        for name in (
            "subject_id", "tenant_id", "agent_id", "agent_version",
            "execution_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.subject_id:
            raise ValueError("SubjectRef.subject_id 不能为空")
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    @property
    def digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    @classmethod
    def from_runtime_identity(
        cls,
        identity: RuntimeIdentity,
        *,
        default_kind: SubjectKind | str = SubjectKind.PERSON,
    ) -> "SubjectRef":
        fallback = (
            default_kind.value
            if isinstance(default_kind, SubjectKind)
            else str(default_kind))
        kind = str(identity.metadata.get("subject_kind") or fallback)
        return cls(
            kind=kind,
            subject_id=identity.principal_id,
            tenant_id=identity.tenant_id,
            metadata={
                "auth_method": identity.auth_method,
                "organization_id": identity.organization_id,
            },
        )

    @classmethod
    def from_verified_principal(
        cls,
        principal: VerifiedPrincipal,
        *,
        default_kind: SubjectKind | str = SubjectKind.PERSON,
    ) -> "SubjectRef":
        fallback = (
            default_kind.value
            if isinstance(default_kind, SubjectKind)
            else str(default_kind))
        kind = str(principal.metadata.get("subject_kind") or fallback)
        return cls(
            kind=kind,
            subject_id=principal.principal_id,
            tenant_id=principal.tenant_id,
            metadata={
                "auth_method": principal.auth_method,
                "organization_id": principal.organization_id,
                "verification_source": PrincipalVerificationSource(
                    principal.source).value,
                "trust_domain": principal.trust_domain,
                "authenticated": principal.authenticated,
                "claims_digest": principal.claims_digest,
                "identity_digest": principal.identity_digest,
            },
        )

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "kind": SubjectKind(self.kind).value,
            "subject_id": self.subject_id,
            "tenant_id": self.tenant_id,
            "agent_id": self.agent_id,
            "agent_version": self.agent_version,
            "execution_id": self.execution_id,
            "metadata": dict(self.metadata),
        }
        if include_digest:
            payload["digest"] = self.digest
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "SubjectRef":
        return cls(
            kind=str(raw.get("kind") or "person"),
            subject_id=str(raw.get("subject_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            agent_version=str(raw.get("agent_version") or ""),
            execution_id=str(raw.get("execution_id") or ""),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class AuthorityBoundaryRef:
    boundary_id: str
    digest: str
    team_id: str
    work_item_id: str
    work_item_run_id: str
    delegation_id: str = ""
    capability_grant_id: str = ""
    policy_version: str = ""

    def __post_init__(self) -> None:
        for name in (
            "boundary_id", "digest", "team_id", "work_item_id",
            "work_item_run_id", "delegation_id", "capability_grant_id",
            "policy_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.boundary_id or not self.digest:
            raise ValueError("AuthorityBoundaryRef 缺少 id/digest")

    def to_dict(self) -> dict[str, str]:
        return {
            "boundary_id": self.boundary_id,
            "digest": self.digest,
            "team_id": self.team_id,
            "work_item_id": self.work_item_id,
            "work_item_run_id": self.work_item_run_id,
            "delegation_id": self.delegation_id,
            "capability_grant_id": self.capability_grant_id,
            "policy_version": self.policy_version,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "AuthorityBoundaryRef":
        return cls(
            boundary_id=str(raw.get("boundary_id") or ""),
            digest=str(raw.get("digest") or ""),
            team_id=str(raw.get("team_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            work_item_run_id=str(raw.get("work_item_run_id") or ""),
            delegation_id=str(raw.get("delegation_id") or ""),
            capability_grant_id=str(
                raw.get("capability_grant_id") or ""),
            policy_version=str(raw.get("policy_version") or ""),
        )


@dataclass(frozen=True)
class WorkItemAuthoritySnapshot:
    snapshot_id: str
    team_id: str
    work_item_id: str
    work_item_run_id: str
    team_manifest_digest: str
    team_manifest_version: int
    membership_revision_id: str
    role_id: str
    role_definition_digest: str
    ingress_principal: SubjectRef
    agent_subject: SubjectRef
    execution_subject: SubjectRef
    principal_digest: str = ""
    verified_principal_digest: str = ""
    delegation_id: str = ""
    delegation_digest: str = ""
    authority_digest: str = ""
    capability_grant_id: str = ""
    capability_grant_digest: str = ""
    credential_grant_ids: tuple[str, ...] = ()
    credential_reference_fingerprints: tuple[str, ...] = ()
    policy_version: str = ""
    policy_digest: str = ""
    approval_case_id: str = ""
    policy_decision_ids: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    allowed_mcp_servers: tuple[str, ...] = ()
    network_domains: tuple[str, ...] = ()
    read_roots: tuple[str, ...] = ()
    write_roots: tuple[str, ...] = ()
    data_scope: tuple[str, ...] = ()
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "snapshot_id", "team_id", "work_item_id", "work_item_run_id",
            "team_manifest_digest", "membership_revision_id", "role_id",
            "role_definition_digest", "principal_digest",
            "verified_principal_digest", "delegation_id",
            "delegation_digest", "authority_digest",
            "capability_grant_id", "capability_grant_digest",
            "policy_version", "policy_digest", "approval_case_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.team_id or not self.work_item_id or not self.work_item_run_id:
            raise ValueError(
                "WorkItemAuthoritySnapshot 缺少 team/work/run")
        object.__setattr__(
            self, "team_manifest_version",
            max(1, int(self.team_manifest_version)))
        for name in (
            "credential_grant_ids", "credential_reference_fingerprints",
            "policy_decision_ids", "allowed_tools",
            "allowed_mcp_servers", "network_domains", "read_roots",
            "write_roots", "data_scope",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        if not self.principal_digest:
            object.__setattr__(
                self, "principal_digest", self.ingress_principal.digest)
        if not self.verified_principal_digest:
            object.__setattr__(
                self,
                "verified_principal_digest",
                self.principal_digest,
            )
        if not self.authority_digest:
            object.__setattr__(
                self,
                "authority_digest",
                _digest({
                    "tools": self.allowed_tools,
                    "mcp": self.allowed_mcp_servers,
                    "network": self.network_domains,
                    "read": self.read_roots,
                    "write": self.write_roots,
                    "data": self.data_scope,
                }),
            )
        if not self.snapshot_id:
            object.__setattr__(
                self,
                "snapshot_id",
                f"authority-{self.digest[:16]}",
            )

    @property
    def digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    @property
    def boundary(self) -> AuthorityBoundaryRef:
        return AuthorityBoundaryRef(
            boundary_id=f"{self.snapshot_id}:boundary",
            digest=self.digest,
            team_id=self.team_id,
            work_item_id=self.work_item_id,
            work_item_run_id=self.work_item_run_id,
            delegation_id=self.delegation_id,
            capability_grant_id=self.capability_grant_id,
            policy_version=self.policy_version,
        )

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "snapshot_id": self.snapshot_id,
            "team_id": self.team_id,
            "work_item_id": self.work_item_id,
            "work_item_run_id": self.work_item_run_id,
            "team_manifest_digest": self.team_manifest_digest,
            "team_manifest_version": self.team_manifest_version,
            "membership_revision_id": self.membership_revision_id,
            "role_id": self.role_id,
            "role_definition_digest": self.role_definition_digest,
            "ingress_principal": self.ingress_principal.to_dict(),
            "agent_subject": self.agent_subject.to_dict(),
            "execution_subject": self.execution_subject.to_dict(),
            "principal_digest": self.principal_digest,
            "verified_principal_digest": self.verified_principal_digest,
            "agent_subject_id": self.agent_subject.subject_id,
            "execution_subject_id": self.execution_subject.subject_id,
            "delegation_id": self.delegation_id,
            "delegation_digest": self.delegation_digest,
            "authority_digest": self.authority_digest,
            "capability_grant_id": self.capability_grant_id,
            "capability_grant_digest": self.capability_grant_digest,
            "credential_grant_ids": list(self.credential_grant_ids),
            "credential_reference_fingerprints": list(
                self.credential_reference_fingerprints),
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "approval_case_id": self.approval_case_id,
            "policy_decision_ids": list(self.policy_decision_ids),
            "allowed_tools": list(self.allowed_tools),
            "allowed_mcp_servers": list(self.allowed_mcp_servers),
            "network_domains": list(self.network_domains),
            "read_roots": list(self.read_roots),
            "write_roots": list(self.write_roots),
            "data_scope": list(self.data_scope),
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }
        if include_digest:
            payload["digest"] = self.digest
        return payload

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "WorkItemAuthoritySnapshot":
        record = cls(
            snapshot_id=str(raw.get("snapshot_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            work_item_run_id=str(raw.get("work_item_run_id") or ""),
            team_manifest_digest=str(
                raw.get("team_manifest_digest") or ""),
            team_manifest_version=int(
                str(raw.get("team_manifest_version") or 1)),
            membership_revision_id=str(
                raw.get("membership_revision_id") or ""),
            role_id=str(raw.get("role_id") or ""),
            role_definition_digest=str(
                raw.get("role_definition_digest") or ""),
            ingress_principal=SubjectRef.from_dict(
                _mapping(raw.get("ingress_principal"))),
            agent_subject=SubjectRef.from_dict(
                _mapping(raw.get("agent_subject"))),
            execution_subject=SubjectRef.from_dict(
                _mapping(raw.get("execution_subject"))),
            principal_digest=str(raw.get("principal_digest") or ""),
            verified_principal_digest=str(
                raw.get("verified_principal_digest") or ""),
            delegation_id=str(raw.get("delegation_id") or ""),
            delegation_digest=str(raw.get("delegation_digest") or ""),
            authority_digest=str(raw.get("authority_digest") or ""),
            capability_grant_id=str(
                raw.get("capability_grant_id") or ""),
            capability_grant_digest=str(
                raw.get("capability_grant_digest") or ""),
            credential_grant_ids=_strings(
                raw.get("credential_grant_ids")),
            credential_reference_fingerprints=_strings(
                raw.get("credential_reference_fingerprints")),
            policy_version=str(raw.get("policy_version") or ""),
            policy_digest=str(raw.get("policy_digest") or ""),
            approval_case_id=str(raw.get("approval_case_id") or ""),
            policy_decision_ids=_strings(raw.get("policy_decision_ids")),
            allowed_tools=_strings(raw.get("allowed_tools")),
            allowed_mcp_servers=_strings(
                raw.get("allowed_mcp_servers")),
            network_domains=_strings(raw.get("network_domains")),
            read_roots=_strings(raw.get("read_roots")),
            write_roots=_strings(raw.get("write_roots")),
            data_scope=_strings(raw.get("data_scope")),
            created_at=float(str(raw.get("created_at") or 0.0)),
            metadata=_mapping(raw.get("metadata")),
        )
        expected = str(raw.get("digest") or "")
        if expected and expected != record.digest:
            raise ValueError("WorkItemAuthoritySnapshot.digest 不匹配")
        return record


@dataclass(frozen=True)
class AuthorityIntersection:
    allowed: bool
    parent_boundary: AuthorityBoundaryRef
    member_id: str
    allowed_tools: tuple[str, ...] = ()
    allowed_mcp_servers: tuple[str, ...] = ()
    credential_grant_ids: tuple[str, ...] = ()
    reapproval_required: bool = False
    reasons: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "member_id", str(self.member_id or "").strip())
        for name in (
            "allowed_tools", "allowed_mcp_servers",
            "credential_grant_ids", "reasons",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(
            self, "reapproval_required",
            bool(self.reapproval_required))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "parent_boundary": self.parent_boundary.to_dict(),
            "member_id": self.member_id,
            "allowed_tools": list(self.allowed_tools),
            "allowed_mcp_servers": list(self.allowed_mcp_servers),
            "credential_grant_ids": list(self.credential_grant_ids),
            "reapproval_required": self.reapproval_required,
            "reasons": list(self.reasons),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "AuthorityIntersection":
        boundary = raw.get("parent_boundary")
        return cls(
            allowed=bool(raw.get("allowed", False)),
            parent_boundary=AuthorityBoundaryRef.from_dict(
                boundary if isinstance(boundary, Mapping) else {}),
            member_id=str(raw.get("member_id") or ""),
            allowed_tools=_strings(raw.get("allowed_tools")),
            allowed_mcp_servers=_strings(
                raw.get("allowed_mcp_servers")),
            credential_grant_ids=_strings(
                raw.get("credential_grant_ids")),
            reapproval_required=bool(
                raw.get("reapproval_required", False)),
            reasons=_strings(raw.get("reasons")),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamSpanLink:
    trace_id: str
    span_id: str
    relation: str = "related"
    attributes: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "trace_id", str(self.trace_id or "").lower())
        object.__setattr__(
            self, "span_id", str(self.span_id or "").lower())
        if not _hex_id(self.trace_id, 32) or not _hex_id(self.span_id, 16):
            raise ValueError("TeamSpanLink 需要 W3C trace/span ID")
        object.__setattr__(
            self, "relation",
            str(self.relation or "related").strip())
        object.__setattr__(
            self, "attributes", _mapping(self.attributes))

    def to_dict(self) -> dict[str, object]:
        return {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "relation": self.relation,
            "attributes": dict(self.attributes),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamSpanLink":
        return cls(
            trace_id=str(raw.get("trace_id") or ""),
            span_id=str(raw.get("span_id") or ""),
            relation=str(raw.get("relation") or "related"),
            attributes=_mapping(raw.get("attributes")),
        )


@dataclass(frozen=True)
class TeamTraceContext:
    team_id: str
    root_task_id: str
    work_item_id: str
    work_item_run_id: str
    session_id: str
    trace: TraceContext
    span_links: tuple[TeamSpanLink, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "team_id", "root_task_id", "work_item_id",
            "work_item_run_id", "session_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.team_id or not self.work_item_id:
            raise ValueError("TeamTraceContext 缺少 team/work")
        if not isinstance(self.trace, TraceContext):
            raise TypeError("TeamTraceContext.trace 类型无效")
        trace_state = {
            **dict(self.trace.trace_state),
            "team_id": self.team_id,
            "task_id": self.root_task_id,
            "work_item_id": self.work_item_id,
            "task_run_id": self.work_item_run_id,
        }
        object.__setattr__(
            self, "trace",
            TraceContext(
                trace_id=self.trace.trace_id,
                span_id=self.trace.span_id,
                parent_span_id=self.trace.parent_span_id,
                trace_flags=self.trace.trace_flags,
                trace_state=trace_state,
            ),
        )
        object.__setattr__(self, "span_links", tuple(self.span_links))

    @classmethod
    def new_root(
        cls,
        *,
        team_id: str,
        root_task_id: str,
        work_item_id: str,
        work_item_run_id: str,
        session_id: str = "",
        span_links: Sequence[TeamSpanLink] = (),
    ) -> "TeamTraceContext":
        return cls(
            team_id=team_id,
            root_task_id=root_task_id,
            work_item_id=work_item_id,
            work_item_run_id=work_item_run_id,
            session_id=session_id,
            trace=TraceContext.new_root(
                seed=f"team:{team_id}:{work_item_id}:{work_item_run_id}"),
            span_links=tuple(span_links),
        )

    @property
    def traceparent(self) -> str:
        return self.trace.traceparent

    def with_session(self, session_id: str) -> "TeamTraceContext":
        return replace(
            self,
            session_id=str(session_id or "").strip(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "team_id": self.team_id,
            "root_task_id": self.root_task_id,
            "work_item_id": self.work_item_id,
            "work_item_run_id": self.work_item_run_id,
            "session_id": self.session_id,
            "traceparent": self.trace.traceparent,
            "parent_span_id": self.trace.parent_span_id,
            "tracestate": dict(self.trace.trace_state),
            "span_links": [item.to_dict() for item in self.span_links],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamTraceContext":
        links = raw.get("span_links")
        trace_state = {
            str(key): str(value)
            for key, value in _mapping(raw.get("tracestate")).items()
        }
        trace = TraceContext.from_traceparent(
            str(raw.get("traceparent") or ""),
            trace_state=trace_state,
        )
        parent_span_id = str(raw.get("parent_span_id") or "")
        if parent_span_id:
            trace = TraceContext(
                trace_id=trace.trace_id,
                span_id=trace.span_id,
                parent_span_id=parent_span_id,
                trace_flags=trace.trace_flags,
                trace_state=trace.trace_state,
            )
        return cls(
            team_id=str(raw.get("team_id") or ""),
            root_task_id=str(raw.get("root_task_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            work_item_run_id=str(raw.get("work_item_run_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            trace=trace,
            span_links=tuple(
                TeamSpanLink.from_dict(item)
                for item in (
                    links
                    if isinstance(links, (list, tuple)) else ())
                if isinstance(item, Mapping)
            ),
        )


@dataclass(frozen=True)
class TeamObservabilityPolicy:
    retention_seconds: float = 2_592_000.0
    sampling_ratio: float = 1.0
    capture_prompt_bodies: bool = False
    capture_tool_arguments: bool = False
    capture_model_output: bool = False
    capture_memory_bodies: bool = False
    redact_sensitive: bool = True
    raw_access_roles: tuple[str, ...] = ("auditor",)
    high_risk_fail_closed: bool = True
    safe_fields: tuple[str, ...] = (
        "event", "status", "outcome", "reason", "decision",
        "policy_version", "duration_ms", "error_type", "count",
        "state_ref", "artifact_refs", "evidence_refs", "revision_ids",
        "trace_id", "span_id", "span_links",
    )

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "retention_seconds",
            max(0.0, float(self.retention_seconds)))
        object.__setattr__(
            self, "sampling_ratio",
            min(1.0, max(0.0, float(self.sampling_ratio))))
        for name in (
            "capture_prompt_bodies", "capture_tool_arguments",
            "capture_model_output", "capture_memory_bodies",
            "redact_sensitive", "high_risk_fail_closed",
        ):
            object.__setattr__(self, name, bool(getattr(self, name)))
        object.__setattr__(
            self, "raw_access_roles", _strings(self.raw_access_roles))
        object.__setattr__(
            self, "safe_fields", _strings(self.safe_fields))

    def should_sample(
        self,
        event_id: str,
        *,
        high_risk: bool = False,
    ) -> bool:
        if high_risk:
            return True
        if self.sampling_ratio >= 1.0:
            return True
        if self.sampling_ratio <= 0.0:
            return False
        bucket = int(_digest(event_id)[:8], 16) / 0xFFFFFFFF
        return bucket < self.sampling_ratio

    def projected_payload(
        self,
        payload: Mapping[str, object],
        *,
        high_risk: bool = False,
    ) -> tuple[Mapping[str, object], tuple[str, ...]]:
        safe = set(self.safe_fields)
        projected = {
            str(key): value for key, value in payload.items()
            if str(key) in safe
        }
        omitted = tuple(sorted(
            str(key) for key in payload if str(key) not in safe))
        if high_risk and self.high_risk_fail_closed and omitted:
            projected["omitted_field_count"] = len(omitted)
        return MappingProxyType(projected), omitted

    def captures_body_field(self, field_name: str) -> bool:
        return {
            "prompt": self.capture_prompt_bodies,
            "prompt_body": self.capture_prompt_bodies,
            "tool_arguments": self.capture_tool_arguments,
            "model_output": self.capture_model_output,
            "memory_body": self.capture_memory_bodies,
        }.get(str(field_name), False)

    def to_dict(self) -> dict[str, object]:
        return {
            "retention_seconds": self.retention_seconds,
            "sampling_ratio": self.sampling_ratio,
            "capture_prompt_bodies": self.capture_prompt_bodies,
            "capture_tool_arguments": self.capture_tool_arguments,
            "capture_model_output": self.capture_model_output,
            "capture_memory_bodies": self.capture_memory_bodies,
            "redact_sensitive": self.redact_sensitive,
            "raw_access_roles": list(self.raw_access_roles),
            "high_risk_fail_closed": self.high_risk_fail_closed,
            "safe_fields": list(self.safe_fields),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "TeamObservabilityPolicy":
        safe_fields = _strings(raw.get("safe_fields"))
        if not safe_fields:
            safe_fields = TeamObservabilityPolicy().safe_fields
        return cls(
            retention_seconds=float(
                str(raw.get("retention_seconds") or 2_592_000.0)),
            sampling_ratio=float(
                str(raw.get("sampling_ratio") or 1.0)),
            capture_prompt_bodies=bool(
                raw.get("capture_prompt_bodies", False)),
            capture_tool_arguments=bool(
                raw.get("capture_tool_arguments", False)),
            capture_model_output=bool(
                raw.get("capture_model_output", False)),
            capture_memory_bodies=bool(
                raw.get("capture_memory_bodies", False)),
            redact_sensitive=bool(raw.get("redact_sensitive", True)),
            raw_access_roles=_strings(raw.get("raw_access_roles"))
            or ("auditor",),
            high_risk_fail_closed=bool(
                raw.get("high_risk_fail_closed", True)),
            safe_fields=safe_fields,
        )


def _hex_id(value: str, length: int) -> bool:
    return (
        len(value) == length
        and re.fullmatch(r"[0-9a-f]+", value) is not None
        and set(value) != {"0"}
    )


__all__ = [
    "AuthorityBoundaryRef",
    "AuthorityIntersection",
    "SubjectKind",
    "SubjectRef",
    "TeamObservabilityPolicy",
    "TeamSpanLink",
    "TeamTraceContext",
    "WorkItemAuthoritySnapshot",
]
