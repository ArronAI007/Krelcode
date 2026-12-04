"""Immutable authority projection and narrowing for one Team WorkItem Run."""

from __future__ import annotations

import hashlib
import json
from typing import Mapping, Sequence

from ....contracts.delegation_verification import DelegationGrant
from ....contracts.identity import RuntimeIdentity
from ....contracts.isolation import TaskCapabilityGrant
from ....contracts.principal import VerifiedPrincipal
from ....contracts.team import (
    TeamManifest,
    TeamMember,
    TeamState,
    TeamWorkItem,
    WorkItemRun,
)
from ....contracts.team_governance import (
    AuthorityBoundaryRef,
    AuthorityIntersection,
    SubjectKind,
    SubjectRef,
    WorkItemAuthoritySnapshot,
)


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


def _layer(
    manifest: TeamManifest,
    item: TeamWorkItem,
    member: TeamMember,
    source: Mapping[str, object],
) -> dict[str, object]:
    merged: dict[str, object] = {}
    for value in (
        manifest.metadata,
        member.metadata,
        _mapping(source.get("metadata")),
        item.metadata,
    ):
        merged.update(value)
    return merged


def _grant(
    source: Mapping[str, object],
    key: str,
) -> object | None:
    value = source.get(key)
    if value is not None:
        return value
    return _mapping(source.get("metadata")).get(key)


def _identity(source: Mapping[str, object]) -> RuntimeIdentity:
    value = source.get("identity")
    if isinstance(value, RuntimeIdentity):
        return value
    return RuntimeIdentity()


def _capability_grant(
    source: Mapping[str, object],
) -> TaskCapabilityGrant | None:
    value = _grant(source, "capability_grant")
    if isinstance(value, TaskCapabilityGrant):
        return value
    if isinstance(value, Mapping):
        try:
            return TaskCapabilityGrant.from_mapping(value)
        except (TypeError, ValueError):
            return None
    return None


def _delegation(
    source: Mapping[str, object],
) -> DelegationGrant | None:
    value = _grant(source, "delegation_grant")
    if isinstance(value, DelegationGrant):
        return value
    if isinstance(value, Mapping) and value.get("grant_id"):
        try:
            return DelegationGrant.from_mapping(value)
        except (TypeError, ValueError):
            return None
    return None


def _credential_ids(
    source: Mapping[str, object],
    metadata: Mapping[str, object],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    grants = source.get("credential_grants")
    if grants is None:
        grants = metadata.get("credential_grants")
    ids: list[str] = []
    fingerprints: list[str] = []
    if isinstance(grants, (list, tuple)):
        for grant in grants:
            grant_id = str(getattr(grant, "grant_id", "") or "").strip()
            if grant_id:
                ids.append(grant_id)
            references = getattr(grant, "references", ())
            if isinstance(references, (list, tuple)):
                for reference in references:
                    fingerprints.append(_digest({
                        "name": str(getattr(reference, "name", "") or ""),
                        "reference": str(
                            getattr(reference, "reference", "") or ""),
                        "delivery": str(
                            getattr(reference, "delivery", "") or ""),
                        "ttl_seconds": int(
                            getattr(reference, "ttl_seconds", 0) or 0),
                    }))
    ids.extend(_strings(
        source.get("credential_grant_ids")
        or metadata.get("credential_grant_ids")))
    return tuple(dict.fromkeys(ids)), tuple(dict.fromkeys(fingerprints))


def build_authority_snapshot(
    manifest: TeamManifest,
    item: TeamWorkItem,
    member: TeamMember,
    state: TeamState,
    run: WorkItemRun,
    *,
    authority_source: Mapping[str, object] | None = None,
) -> WorkItemAuthoritySnapshot:
    """Project one Run's execution boundary without retaining secrets."""
    source = _mapping(authority_source)
    metadata = _layer(manifest, item, member, source)
    identity = _identity(source)
    verified_principal = source.get("verified_principal")
    if isinstance(verified_principal, VerifiedPrincipal):
        principal = SubjectRef.from_verified_principal(
            verified_principal,
            default_kind=SubjectKind.PERSON,
        )
        verified_principal_digest = verified_principal.identity_digest
    else:
        principal = SubjectRef.from_runtime_identity(
            identity,
            default_kind=SubjectKind.PERSON,
        )
        verified_principal_digest = str(
            metadata.get("verified_principal_digest") or principal.digest)
    agent_version = str(
        metadata.get("agent_version") or member.definition or "")
    agent_subject = SubjectRef(
        kind=SubjectKind.AGENT,
        subject_id=member.agent_id,
        tenant_id=identity.tenant_id,
        agent_id=member.agent_id,
        agent_version=agent_version,
        metadata={"team_role": member.role},
    )
    execution_subject = SubjectRef(
        kind=SubjectKind.EXECUTION,
        subject_id=run.run_id,
        tenant_id=identity.tenant_id,
        agent_id=member.agent_id,
        agent_version=agent_version,
        execution_id=run.run_id,
        metadata={
            "workspace_ref": run.workspace_ref,
            "environment_ref": run.environment_ref,
        },
    )
    membership = state.latest_membership(member.agent_id)
    role_id = member.role or item.role
    role = manifest.role_definition(role_id)
    capability = _capability_grant(source)
    delegation = _delegation(source)
    credential_ids, credential_fingerprints = _credential_ids(
        source, metadata)
    template_tools = _strings(
        source.get("tool_allowlist")
        if source.get("tool_allowlist") is not None
        else metadata.get("allowed_tools"))
    tools = (
        _intersection(template_tools, member.allowed_tools)
        if template_tools and member.allowed_tools
        else member.allowed_tools or template_tools)
    mcp_servers = _strings(
        source.get("mcp_servers")
        or metadata.get("mcp_servers")
        or member.mcp_servers)
    intersection_raw = metadata.get("authority_intersection")
    intersection = (
        intersection_raw if isinstance(intersection_raw, Mapping) else {})
    if intersection:
        tools = _strings(intersection.get("allowed_tools")) or tools
        mcp_servers = (
            _strings(intersection.get("allowed_mcp_servers"))
            or mcp_servers)
        credential_ids = (
            _strings(metadata.get("credential_grant_ids"))
            or _strings(intersection.get("credential_grant_ids")))
        credential_fingerprints = ()
    delegation_id = str(
        metadata.get("delegation_id")
        or (delegation.delegation_id if delegation else ""))
    delegation_digest = str(
        metadata.get("delegation_digest")
        or (
            delegation.authority_digest
            or _digest(delegation.to_dict())
            if delegation is not None else ""))
    policy_version = str(
        metadata.get("policy_version")
        or manifest.metadata.get("policy_version")
        or "")
    policy_digest = str(
        metadata.get("policy_digest")
        or _digest({
            "policy_version": policy_version,
            "team_version": manifest.version,
            "acceptance_criteria": manifest.acceptance_criteria,
        }))
    authority_digest = str(
        metadata.get("authority_digest")
        or (delegation.authority_digest if delegation else ""))
    network_domains = (
        capability.network_domains if capability is not None
        else _strings(metadata.get("network_domains")))
    read_roots = (
        capability.read_roots if capability is not None
        else _strings(metadata.get("read_roots")))
    write_roots = (
        capability.write_roots if capability is not None
        else _strings(metadata.get("write_roots")))
    data_scope = _strings(metadata.get("data_scope"))
    if intersection:
        intersection_metadata = _mapping(intersection.get("metadata"))
        network_domains = (
            _strings(intersection_metadata.get("network_domains"))
            or network_domains)
        read_roots = (
            _strings(intersection_metadata.get("read_roots"))
            or read_roots)
        write_roots = (
            _strings(intersection_metadata.get("write_roots"))
            or write_roots)
        data_scope = (
            _strings(intersection_metadata.get("data_scope"))
            or data_scope)
    capability_id = (
        str(metadata.get("capability_grant_id") or "")
        if intersection else (
            capability.grant_id if capability is not None
            else str(metadata.get("capability_grant_id") or "")))
    capability_digest = (
        str(metadata.get("capability_grant_digest") or "")
        if intersection else (
            capability.digest if capability is not None
            else str(metadata.get("capability_grant_digest") or "")))
    return WorkItemAuthoritySnapshot(
        snapshot_id="",
        team_id=manifest.team_id,
        work_item_id=item.work_item_id,
        work_item_run_id=run.run_id,
        team_manifest_digest=manifest.digest,
        team_manifest_version=manifest.version,
        membership_revision_id=(
            membership.revision_id if membership is not None
            else f"membership-unversioned:{member.agent_id}"),
        role_id=role_id,
        role_definition_digest=(
            _digest(role.to_dict())
            if role is not None else _digest({"role_id": role_id})),
        ingress_principal=principal,
        agent_subject=agent_subject,
        execution_subject=execution_subject,
        principal_digest=principal.digest,
        verified_principal_digest=verified_principal_digest,
        delegation_id=delegation_id,
        delegation_digest=delegation_digest,
        authority_digest=authority_digest,
        capability_grant_id=capability_id,
        capability_grant_digest=capability_digest,
        credential_grant_ids=credential_ids,
        credential_reference_fingerprints=credential_fingerprints,
        policy_version=policy_version,
        policy_digest=policy_digest,
        approval_case_id=str(
            metadata.get("approval_case_id") or ""),
        policy_decision_ids=_strings(
            metadata.get("policy_decision_ids")),
        allowed_tools=tools,
        allowed_mcp_servers=mcp_servers,
        network_domains=network_domains,
        read_roots=read_roots,
        write_roots=write_roots,
        data_scope=data_scope,
        metadata={
            "subject_kind": SubjectKind(principal.kind).value,
            "parent_boundary": (
                metadata.get("authority_boundary")
                if isinstance(metadata.get("authority_boundary"), Mapping)
                else {}),
        },
    )


def intersect_authority(
    parent: WorkItemAuthoritySnapshot,
    member: TeamMember,
    *,
    workspace_ref: str = "",
) -> AuthorityIntersection:
    """Narrow a source Run boundary for another execution subject."""
    tools = _intersection(parent.allowed_tools, member.allowed_tools)
    mcp_servers = _intersection(
        parent.allowed_mcp_servers, member.mcp_servers)
    member_scope = _strings(member.metadata.get("data_scope"))
    if member_scope:
        data_scope = _intersection(parent.data_scope, member_scope)
    else:
        data_scope = parent.data_scope
    network_domains = _intersection(
        parent.network_domains,
        _strings(member.metadata.get("network_domains")),
    )
    read_roots = _intersection(
        parent.read_roots,
        _strings(member.metadata.get("read_roots")),
    )
    write_roots = _intersection(
        parent.write_roots,
        _strings(member.metadata.get("write_roots")),
    )
    reasons: list[str] = []
    if member.agent_id != parent.agent_subject.subject_id:
        reasons.append("execution_subject_changed")
    if tools != parent.allowed_tools:
        reasons.append("tool_scope_narrowed")
    if mcp_servers != parent.allowed_mcp_servers:
        reasons.append("mcp_scope_narrowed")
    if data_scope != parent.data_scope:
        reasons.append("data_scope_narrowed")
    execution_changed = (
        member.agent_id != parent.agent_subject.subject_id)
    reapproval_required = bool(
        execution_changed
        and (
            parent.approval_case_id
            or parent.capability_grant_id
            or parent.credential_grant_ids))
    if reapproval_required:
        if parent.approval_case_id:
            reasons.append("approval_execution_subject_changed")
        if parent.capability_grant_id:
            reasons.append("capability_grant_reissue_required")
        if parent.credential_grant_ids:
            reasons.append("credential_grant_reissue_required")
    return AuthorityIntersection(
        allowed=True,
        parent_boundary=parent.boundary,
        member_id=member.agent_id,
        allowed_tools=tools,
        allowed_mcp_servers=mcp_servers,
        credential_grant_ids=(),
        reapproval_required=reapproval_required,
        reasons=tuple(reasons),
        metadata={
            "data_scope": list(data_scope),
            "network_domains": list(network_domains),
            "read_roots": list(read_roots),
            "write_roots": list(write_roots),
            "workspace_ref": workspace_ref,
            "credential_reissue_required": bool(
                parent.credential_grant_ids),
            "capability_reissue_required": bool(
                parent.capability_grant_id),
        },
    )


def authority_boundary(
    snapshot: WorkItemAuthoritySnapshot,
) -> AuthorityBoundaryRef:
    return snapshot.boundary


def _intersection(
    parent: Sequence[str],
    target: Sequence[str],
) -> tuple[str, ...]:
    if not parent:
        return tuple(target)
    if not target:
        return tuple(parent)
    return tuple(item for item in parent if item in set(target))


__all__ = [
    "authority_boundary",
    "build_authority_snapshot",
    "intersect_authority",
]
