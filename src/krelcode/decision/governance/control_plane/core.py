"""Provider-neutral governance evaluator.

This module combines identity, local policy, permission mode, tool
allowlists, Sandbox profile, plugin trust, Prompt release identity and artifact
versions into one deterministic decision. Enforcement remains in each owning
execution boundary.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Callable, Mapping, Optional, Sequence

from krelcode.core.messages import ToolCall
from krelcode.contracts.governance import ArtifactIdentity, AuditCorrelation, GovernanceDecision, GovernanceRequest, PolicyVersion, SecurityDecision, SecurityDecisionValue
from krelcode.contracts.runtime_task import PermissionMode
from krelcode.contracts.agent_authority import ApprovalDecision
from krelcode.contracts.security_flow import SecuritySink


class DefaultControlPlane:
    """Evaluate every governance input without executing any side effect."""

    async def evaluate(self, request: GovernanceRequest) -> GovernanceDecision:
        return self.evaluate_sync(request)

    def evaluate_sync(self, request: GovernanceRequest) -> GovernanceDecision:
        policy = request.local_policy
        denials: list[str] = []
        constraints: list[str] = []
        checked: list[str] = [
            "identity",
            "local_policy",
            "permission_mode",
            "tool_allowlist",
            "sandbox_profile",
            "plugin_trust",
            "prompt_release",
            "artifact_version",
            "agent_authority",
            "risk_context",
            "budget_context",
            "approval_history",
            "source_provenance",
            "tool_definition_trust",
            "agent_identity_lifecycle",
        ]
        approval_required = False
        approval_reasons: list[str] = []

        identity = request.identity
        subject = str(getattr(identity, "subject", "") or "")
        if _policy_bool(policy, "require_sso") and identity is None:
            denials.append("本地策略要求 SSO 身份，但当前请求没有已验证身份")
        if identity is not None:
            expires_at = _float(getattr(identity, "expires_at", 0.0))
            if expires_at > 0 and expires_at <= time.time():
                denials.append("身份凭据已过期")
        agent_identity = request.agent_identity
        require_agent_identity = _policy_bool(
            policy, "require_agent_identity")
        if require_agent_identity and not agent_identity.identity_id:
            denials.append("本地策略要求已注册 Agent identity")
        elif agent_identity.identity_id and not agent_identity.valid:
            denials.append(
                agent_identity.reason or "Agent identity 校验失败")

        requested_mode = request.runtime.permission_mode
        effective_mode = requested_mode
        clamp = getattr(policy, "clamp_permission_mode", None)
        if callable(clamp):
            try:
                effective_mode = PermissionMode(clamp(requested_mode))
            except (TypeError, ValueError):
                effective_mode = requested_mode
                denials.append("本地策略返回了无效权限模式")
        if effective_mode is not requested_mode:
            constraints.append(
                f"权限模式从 {requested_mode.value} 收窄为 "
                f"{effective_mode.value}")

        allowlist = _effective_tool_allowlist(request)
        if request.tool_name:
            if allowlist is not None and not any(
                fnmatch.fnmatchcase(request.tool_name, pattern)
                for pattern in allowlist
            ):
                denials.append(f"工具 allowlist 不允许 {request.tool_name}")
            managed_deny = request.runtime.managed_tool_denylist or frozenset()
            if any(
                fnmatch.fnmatchcase(request.tool_name, pattern)
                for pattern in managed_deny
            ):
                denials.append(f"企业工具 denylist 禁止 {request.tool_name}")
            deny_reason = getattr(policy, "deny_tool_reason", None)
            if callable(deny_reason):
                reason = deny_reason(
                    ToolCall(
                        id=request.audit.request_id or "governance",
                        name=request.tool_name,
                        arguments=dict(request.tool_arguments),
                    ),
                    request.workspace_root,
                )
                if reason:
                    denials.append(str(reason))

        sandbox = request.sandbox_profile
        if (
            not sandbox.enabled
            and _policy_enabled(policy)
            and not _policy_bool(policy, "allow_no_sandbox")
        ):
            denials.append("本地策略禁止关闭 Sandbox")

        plugin = request.plugin_trust
        if plugin.name and _policy_bool(policy, "disable_plugins"):
            denials.append("本地策略已禁用插件")
        if plugin.required and (
            not plugin.allowed
            or plugin.trust_status in {"invalid", "untrusted", "revoked"}
        ):
            denials.append(
                f"插件信任校验未通过: {plugin.name or '(unknown)'}")

        prompt = request.prompt_release
        if prompt.required:
            if not prompt.approved:
                denials.append("Prompt release 尚未获批")
            if not prompt.release_id or not prompt.release_hash:
                denials.append("Prompt release 缺少 id/hash")
            if (
                prompt.expected_release_id
                and prompt.release_id != prompt.expected_release_id
            ):
                denials.append(
                    "Prompt release id 与治理要求不一致: "
                    f"{prompt.release_id} != {prompt.expected_release_id}")
            if (
                prompt.expected_release_hash
                and prompt.release_hash != prompt.expected_release_hash
            ):
                denials.append("Prompt release hash 与治理要求不一致")

        for artifact in request.artifacts:
            _evaluate_artifact(artifact, denials)

        risk = request.risk.lower()
        data_sensitivity = request.data_sensitivity.lower()
        side_effect = request.side_effect.lower()
        reversibility = request.reversibility.lower()
        if risk in {"high", "critical"}:
            approval_required = True
            reason = f"Action 风险等级要求人工审批: {risk}"
            constraints.append(reason)
            approval_reasons.append(reason)
        if data_sensitivity in {"restricted", "secret"} and side_effect != "none":
            approval_required = True
            reason = f"敏感数据 Action 要求人工审批: {data_sensitivity}"
            constraints.append(reason)
            approval_reasons.append(reason)
        if reversibility == "irreversible" and side_effect != "none":
            approval_required = True
            constraints.append("不可逆 Action 要求人工审批")
            approval_reasons.append("不可逆 Action 要求人工审批")
        budget_state = dict(request.budget_state)
        if bool(budget_state.get("hard_exhausted", False)):
            denials.append("Action 预算已耗尽")

        provenance = request.provenance
        if provenance.untrusted_present:
            constraints.append(
                "Action 上下文包含不可信来源: "
                + ", ".join(provenance.source_types))
            external_step_up = _policy_bool(
                policy,
                "require_approval_for_untrusted_external_actions",
                default=True,
            )
            local_step_up = _policy_bool(
                policy,
                "require_approval_for_untrusted_process_or_write",
            )
            if _provenance_requires_step_up(
                provenance,
                require_external=external_step_up,
                require_process_or_write=local_step_up,
            ):
                approval_required = True
                step_up_reason = "不可信来源触达高风险 Action sink，要求人工确认"
                constraints.append(step_up_reason)
                approval_reasons.append(step_up_reason)
            if _policy_bool(
                policy, "deny_untrusted_external_actions"
            ) and bool(set(provenance.sinks) & {
                SecuritySink.NETWORK,
                SecuritySink.EXTERNAL_TOOL,
                SecuritySink.EXTERNAL_STATE,
                SecuritySink.SUBAGENT,
            }):
                denials.append(
                    "本地策略禁止不可信上下文直接触发外部副作用")

        definition = request.metadata.get("tool_definition")
        definition = (
            definition if isinstance(definition, Mapping) else {})
        definition_status = str(definition.get("status") or "")
        if bool(definition.get("requires_reauthorization", False)):
            if definition_status == "revoked":
                denials.append("Tool definition trust 已撤销")
            else:
                approval_required = True
                definition_reason = (
                    "Tool definition 发生变化，要求重新授权: "
                    f"{definition.get('reason') or definition_status or 'changed'}"
                )
                constraints.append(definition_reason)
                approval_reasons.append(definition_reason)

        authority_decision = None
        if request.authority is not None and request.tool_name:
            authority_decision = request.authority.evaluate_tool(
                request.tool_name,
                request.tool_arguments,
                mcp_server=request.mcp_server,
                tool_source=request.tool_source,
            )
            if authority_decision.decision is ApprovalDecision.DENY:
                denials.append(authority_decision.reason)
            elif (
                authority_decision.decision
                is ApprovalDecision.REQUIRE_APPROVAL
            ):
                approval_required = True
                authority_reason = (
                    authority_decision.reason
                    or "AgentContract 要求人工审批"
                )
                constraints.append(authority_reason)
                approval_reasons.append(authority_reason)

        audit = _normalized_audit(request.audit)
        policy_version = _policy_version(policy, request.policy_version)
        denied_reason = "; ".join(dict.fromkeys(denials))
        approval_reason = (
            "; ".join(dict.fromkeys(approval_reasons))
            if approval_required else ""
        )
        security_decision = SecurityDecision(
            policy_id=policy_version.label,
            policy_version=policy_version.version,
            resource=request.resource or request.tool_name,
            action=request.action,
            decision=(
                SecurityDecisionValue.DENY
                if denials else (
                    SecurityDecisionValue.REQUIRE_APPROVAL
                    if approval_required
                    else SecurityDecisionValue.ALLOW
                )
            ),
            reason=denied_reason or approval_reason,
            sandbox_profile=sandbox,
            trace_id=audit.trace_id or audit.correlation_id,
            evidence={
                "checked": tuple(checked),
                "policy_digest": policy_version.digest,
                "approval_required": approval_required,
                "authority_rule": (
                    authority_decision.rule_id
                    if authority_decision is not None else ""),
                "risk": risk,
                "data_sensitivity": data_sensitivity,
                "side_effect": side_effect,
                "reversibility": reversibility,
                "target_versions": dict(request.target_versions),
                "historical_approvals": list(request.historical_approvals),
                "source_provenance": provenance.to_dict(),
                "tool_definition": definition,
                "agent_identity": agent_identity.to_dict(),
            },
        )
        return GovernanceDecision(
            allowed=not denials,
            reason=denied_reason,
            policy_version=policy_version,
            identity_subject=subject,
            permission_mode=effective_mode,
            tool_allowlist=allowlist,
            sandbox_profile=sandbox,
            plugin_trust=plugin,
            prompt_release=prompt,
            artifacts=request.artifacts,
            audit=audit,
            constraints=tuple(constraints),
            evidence={
                "checked": tuple(checked),
                "local_policy": _policy_evidence(policy),
                "request_id": audit.request_id,
                "resource": request.resource,
                "action": request.action,
                "risk": risk,
                "data_sensitivity": data_sensitivity,
                "side_effect": side_effect,
                "reversibility": reversibility,
                "purpose": request.purpose,
                "task_stage": request.task_stage,
                "target_versions": dict(request.target_versions),
                "budget_state": budget_state,
                "historical_approvals": list(request.historical_approvals),
                "source_provenance": provenance.to_dict(),
                "tool_definition": definition,
                "agent_identity": agent_identity.to_dict(),
            },
            security_decision=security_decision,
        )


ControlPlane = DefaultControlPlane


def _effective_tool_allowlist(
    request: GovernanceRequest,
) -> Optional[frozenset[str]]:
    runtime = request.runtime
    transient = runtime.tool_allowlist
    managed = runtime.managed_tool_allowlist
    if transient is None:
        return frozenset(managed) if managed is not None else None
    if managed is None:
        return frozenset(transient)
    return frozenset(
        name for name in transient
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in managed)
    )


def _evaluate_artifact(
    artifact: ArtifactIdentity,
    denials: list[str],
) -> None:
    label = artifact.id or f"{artifact.kind}:(unknown)"
    if artifact.required and (
        not artifact.kind or not artifact.id or not artifact.version
    ):
        denials.append(f"Artifact 缺少 kind/id/version: {label}")
    if artifact.required and not artifact.digest:
        denials.append(f"Artifact 缺少内容摘要: {label}")
    if artifact.expected_digest and (
        artifact.digest != artifact.expected_digest
    ):
        denials.append(f"Artifact 版本摘要不匹配: {label}")


def _normalized_audit(value: AuditCorrelation) -> AuditCorrelation:
    correlation_id = value.correlation_id
    if not correlation_id:
        parts = (
            value.session_id,
            value.turn_id,
            value.request_id or value.trace_id,
        )
        correlation_id = ":".join(part for part in parts if part)
    return replace(value, correlation_id=correlation_id)


def _policy_version(
    policy: object | None,
    explicit: PolicyVersion,
) -> PolicyVersion:
    metadata = _policy_evidence(policy)
    digest = explicit.digest
    if not digest:
        encoded = json.dumps(
            metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
    return PolicyVersion(
        version=(
            explicit.version
            or str(getattr(policy, "policy_version", "") or "0")),
        source=(
            explicit.source
            if explicit.source != "local"
            else str(getattr(policy, "source", "") or "local")),
        digest=digest,
    )


def _policy_evidence(policy: object | None) -> dict[str, object]:
    if policy is None:
        return {"enabled": False, "source": "local"}
    audit_metadata = getattr(policy, "audit_metadata", None)
    if callable(audit_metadata):
        try:
            value = audit_metadata()
        except Exception:
            value = {}
        if isinstance(value, dict):
            return dict(value)
    return {
        "enabled": _policy_enabled(policy),
        "version": str(getattr(policy, "policy_version", "") or ""),
        "source": str(getattr(policy, "source", "") or ""),
    }


def _policy_enabled(policy: object | None) -> bool:
    return bool(getattr(policy, "enabled", False))


def _policy_bool(
    policy: object | None,
    name: str,
    *,
    default: bool = False,
) -> bool:
    return (
        bool(getattr(policy, name, default))
        if policy is not None else default
    )


def _provenance_requires_step_up(
    provenance: object,
    *,
    require_external: bool,
    require_process_or_write: bool,
) -> bool:
    if not bool(getattr(provenance, "untrusted_present", False)):
        return False
    sinks = set(getattr(provenance, "sinks", ()))
    external = {
        SecuritySink.NETWORK,
        SecuritySink.EXTERNAL_TOOL,
        SecuritySink.EXTERNAL_STATE,
        SecuritySink.SUBAGENT,
    }
    if require_external and bool(sinks & external):
        return True
    return bool(
        require_process_or_write
        and sinks & {SecuritySink.FILE_WRITE, SecuritySink.PROCESS}
    )


def _float(value: object) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError, OverflowError):
        return 0.0




class ByzantineQuorumStatus(str, Enum):
    PENDING = "pending"
    COMMITTED = "committed"
    CONFLICT = "conflict"
    FAILED = "failed"


@dataclass(frozen=True)
class ByzantineVote:
    replica_id: str
    proposal_id: str
    round_id: str
    result_digest: str
    signature: str = ""
    issued_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "replica_id", "proposal_id", "round_id",
            "result_digest", "signature",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.replica_id or not self.proposal_id:
            raise ValueError("ByzantineVote 缺少 replica/proposal")
        if not self.round_id or not self.result_digest:
            raise ValueError("ByzantineVote 缺少 round/result_digest")
        object.__setattr__(
            self, "issued_at", max(0.0, float(self.issued_at or 0.0)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
    def signing_payload(self) -> dict[str, object]:
        return {
            "replica_id": self.replica_id,
            "proposal_id": self.proposal_id,
            "round_id": self.round_id,
            "result_digest": self.result_digest,
            "issued_at": self.issued_at,
        }
    def to_dict(self) -> dict[str, object]:
        return {
            **self.signing_payload(),
            "signature": self.signature,
            "metadata": dict(self.metadata),
        }
@dataclass(frozen=True)
class ByzantineDecision:
    proposal_id: str
    round_id: str
    status: ByzantineQuorumStatus | str
    result_digest: str = ""
    quorum_size: int = 0
    votes: tuple[ByzantineVote, ...] = ()
    faulty_replicas: tuple[str, ...] = ()
    certificate_digest: str = ""
    reason: str = ""
    requires_human: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)
    def __post_init__(self) -> None:
        object.__setattr__(
            self, "status", ByzantineQuorumStatus(self.status))
        object.__setattr__(
            self, "result_digest", str(self.result_digest or "").strip())
        object.__setattr__(
            self, "quorum_size", max(0, int(self.quorum_size)))
        object.__setattr__(self, "votes", tuple(self.votes))
        object.__setattr__(
            self, "faulty_replicas",
            tuple(dict.fromkeys(str(item) for item in self.faulty_replicas)))
        object.__setattr__(
            self, "certificate_digest",
            str(self.certificate_digest or "").strip())
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(
            self, "requires_human", bool(self.requires_human))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def committed(self) -> bool:
        return self.status is ByzantineQuorumStatus.COMMITTED

    def to_dict(self) -> dict[str, object]:
        return {
            "proposal_id": self.proposal_id,
            "round_id": self.round_id,
            "status": ByzantineQuorumStatus(self.status).value,
            "result_digest": self.result_digest,
            "quorum_size": self.quorum_size,
            "votes": [vote.to_dict() for vote in self.votes],
            "faulty_replicas": list(self.faulty_replicas),
            "certificate_digest": self.certificate_digest,
            "reason": self.reason,
            "requires_human": self.requires_human,
            "metadata": dict(self.metadata),
        }


class ByzantineQuorumCoordinator:
    """Signed-vote quorum coordinator with equivocation detection.

    This is a single-process BFT decision primitive for replicated agents /
    verifiers.  It requires ``N >= 3f + 1`` configured replicas and commits only
    when ``2f + 1`` (or a stricter configured quorum) distinct authorized
    replicas sign the same result.  A replica that signs conflicting results in
    one round is marked faulty; more than ``f`` faulty replicas or two competing
    certificates fail closed and require human resolution.
    """

    def __init__(
        self,
        replica_ids: Sequence[str],
        *,
        max_faults: int = 1,
        quorum_size: Optional[int] = None,
        signing_key: bytes | str = b"",
        clock: Callable[[], float] | None = None,
    ) -> None:
        replicas = tuple(dict.fromkeys(
            str(item).strip() for item in replica_ids
            if str(item).strip()))
        faults = max(0, int(max_faults))
        if len(replicas) < 3 * faults + 1:
            raise ValueError(
                "Byzantine quorum 需要 N >= 3f + 1 个副本: "
                f"N={len(replicas)} f={faults}")
        quorum = 2 * faults + 1 if quorum_size is None else int(quorum_size)
        if quorum < 2 * faults + 1 or quorum > len(replicas):
            raise ValueError(
                "Byzantine quorum_size 必须位于 2f+1 与 N 之间")
        key = signing_key.encode("utf-8") if isinstance(signing_key, str) else bytes(signing_key)
        if not key:
            raise ValueError("ByzantineQuorumCoordinator 需要 signing_key")
        self.replica_ids = frozenset(replicas)
        self.max_faults = faults
        self.quorum_size = quorum
        self._key = key
        self._clock = clock or time.time
        self._votes: dict[
            tuple[str, str], dict[str, ByzantineVote]] = {}
        self._faulty: dict[tuple[str, str], set[str]] = {}
        self._decisions: dict[
            tuple[str, str], ByzantineDecision] = {}

    def _signature(self, vote: ByzantineVote) -> str:
        encoded = json.dumps(
            vote.signing_payload(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hmac.new(self._key, encoded, hashlib.sha256).hexdigest()

    def sign_vote(
        self,
        replica_id: str,
        proposal_id: str,
        round_id: str,
        result_digest: str,
        *,
        issued_at: Optional[float] = None,
        metadata: Optional[Mapping[str, object]] = None,
    ) -> ByzantineVote:
        replica = str(replica_id or "").strip()
        if replica not in self.replica_ids:
            raise ValueError(f"未知 Byzantine 副本: {replica_id!r}")
        unsigned = ByzantineVote(
            replica_id=replica,
            proposal_id=proposal_id,
            round_id=round_id,
            result_digest=result_digest,
            issued_at=(
                float(self._clock()) if issued_at is None
                else float(issued_at)
            ),
            metadata=metadata or {},
        )
        return replace(unsigned, signature=self._signature(unsigned))

    def submit(self, vote: ByzantineVote) -> ByzantineDecision:
        key = (vote.proposal_id, vote.round_id)
        votes = self._votes.setdefault(key, {})
        faulty = self._faulty.setdefault(key, set())
        if vote.replica_id not in self.replica_ids:
            return self._decision(
                key,
                ByzantineQuorumStatus.FAILED,
                reason=f"未授权副本: {vote.replica_id}",
                requires_human=True,
            )
        expected = self._signature(vote)
        if not vote.signature or not hmac.compare_digest(
            vote.signature, expected
        ):
            faulty.add(vote.replica_id)
            return self._decision(
                key,
                ByzantineQuorumStatus.FAILED,
                reason=f"副本 {vote.replica_id} 签名无效",
                requires_human=True,
            )
        existing = votes.get(vote.replica_id)
        if existing is not None:
            if existing.result_digest == vote.result_digest:
                return self._decision(key, None)
            # Equivocation: same replica signed two different results in one round.
            faulty.add(vote.replica_id)
            return self._decision(
                key,
                None,
                reason=f"副本 {vote.replica_id} 存在相互矛盾投票",
                requires_human=len(faulty) > self.max_faults,
            )
        votes[vote.replica_id] = vote
        return self._decision(key, None)

    def decision(self, proposal_id: str, round_id: str) -> ByzantineDecision:
        return self._decision((proposal_id, round_id), None)

    def _decision(
        self,
        key: tuple[str, str],
        forced_status: Optional[ByzantineQuorumStatus],
        *,
        reason: str = "",
        requires_human: bool = False,
    ) -> ByzantineDecision:
        proposal_id, round_id = key
        votes = self._votes.get(key, {})
        faulty = self._faulty.get(key, set())
        if forced_status is not None:
            decision = ByzantineDecision(
                proposal_id=proposal_id,
                round_id=round_id,
                status=forced_status,
                quorum_size=self.quorum_size,
                votes=tuple(sorted(votes.values(), key=lambda item: item.replica_id)),
                faulty_replicas=tuple(sorted(faulty)),
                reason=reason,
                requires_human=requires_human,
            )
            self._decisions[key] = decision
            return decision
        if len(faulty) > self.max_faults:
            decision = self._build(
                key, votes, faulty, ByzantineQuorumStatus.FAILED,
                reason=(
                    f"故障副本数 {len(faulty)} 超过容忍上限 "
                    f"{self.max_faults}"),
                requires_human=True)
            self._decisions[key] = decision
            return decision
        usable = [
            vote for vote in votes.values()
            if vote.replica_id not in faulty
        ]
        grouped: dict[str, list[ByzantineVote]] = {}
        for vote in usable:
            grouped.setdefault(vote.result_digest, []).append(vote)
        certified = [
            (digest, group) for digest, group in grouped.items()
            if len({item.replica_id for item in group}) >= self.quorum_size
        ]
        if len(certified) > 1:
            decision = self._build(
                key, votes, faulty, ByzantineQuorumStatus.CONFLICT,
                reason="多个结果同时取得法定人数，交给人工裁决",
                requires_human=True)
        elif len(certified) == 1:
            digest, group = certified[0]
            decision = self._build(
                key, votes, faulty, ByzantineQuorumStatus.COMMITTED,
                result_digest=digest,
                reason=f"{len(group)} 个副本签名达到 quorum",
                certificate_votes=group,
            )
        elif reason:
            decision = self._build(
                key, votes, faulty, ByzantineQuorumStatus.PENDING,
                reason=reason,
                requires_human=requires_human)
        else:
            decision = self._build(
                key, votes, faulty, ByzantineQuorumStatus.PENDING,
                reason="等待法定人数签名",
            )
        self._decisions[key] = decision
        return decision

    def _build(
        self,
        key: tuple[str, str],
        votes: Mapping[str, ByzantineVote],
        faulty: set[str],
        status: ByzantineQuorumStatus,
        *,
        result_digest: str = "",
        reason: str = "",
        requires_human: bool = False,
        certificate_votes: Optional[Sequence[ByzantineVote]] = None,
    ) -> ByzantineDecision:
        proposal_id, round_id = key
        certificate = sorted(
            certificate_votes or (), key=lambda item: item.replica_id)
        certificate_digest = ""
        if certificate:
            certificate_digest = hashlib.sha256(json.dumps(
                [item.to_dict() for item in certificate],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
        return ByzantineDecision(
            proposal_id=proposal_id,
            round_id=round_id,
            status=status,
            result_digest=result_digest,
            quorum_size=self.quorum_size,
            votes=tuple(sorted(
                votes.values(), key=lambda item: item.replica_id)),
            faulty_replicas=tuple(sorted(faulty)),
            certificate_digest=certificate_digest,
            reason=reason,
            requires_human=requires_human,
        )


__all__ = [
    "ByzantineDecision",
    "ByzantineQuorumCoordinator",
    "ByzantineQuorumStatus",
    "ByzantineVote",
    "ControlPlane",
    "DefaultControlPlane",
]
