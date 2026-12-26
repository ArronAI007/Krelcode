"""Runtime-side application and revalidation of Action approval grants."""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Mapping, Optional, cast

from ....contracts.approvals import (
    ApprovalGrant,
    ApprovalScope,
    validate_approval_grant,
)
from ....contracts.approval_consumption import (
    ApprovalConsumptionConflict,
    ApprovalConsumptionStoreError,
    ApprovalGrantConsumption,
    ApprovalGrantConsumptionStatus,
)
from ....contracts.governance import GovernanceDecision, SecurityDecision, SecurityDecisionValue
from ....contracts.tool import (
    ToolContext,
    ToolDescriptor,
    ToolExecutionRuntime,
    ToolSource,
)
from ....contracts.tool_definition_trust import (
    ToolDefinitionTrustDecision,
    ToolDefinitionTrustStatus,
)
from ....contracts.tool_execution import ActionRequest, ToolExecutionResult
from ....contracts.tool_execution import ActionResultStatus, ActionStatus
from ....core.messages import ToolCall
from ....core.events import ApprovalResolved
from ....core.fsutils import file_target_versions
from .tool_governance import _emit_security_decision, _security_decision
from .action_plane import emit_action_state
from ..assemble.runtime_ports import ToolTurnHostPort


async def reject_untrusted_definition(
    host: ToolTurnHostPort,
    definition_decision: Optional[ToolDefinitionTrustDecision],
    governance_decision: GovernanceDecision,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    runtime: ToolExecutionRuntime,
) -> Optional[ToolExecutionResult]:
    if (
        definition_decision is None
        or not definition_decision.requires_reauthorization
        or descriptor.source not in {
            ToolSource.PLUGIN,
            ToolSource.MCP,
            ToolSource.SUBAGENT,
        }
    ):
        return None
    status = ToolDefinitionTrustStatus(definition_decision.status)
    reason = (
        "工具定义未通过信任校验（"
        f"{status.value}）："
        f"{definition_decision.reason}；请先审批该工具定义"
    )
    security_decision = _security_decision(
        governance_decision,
        tool_call,
        decision=SecurityDecisionValue.DENY,
        policy_id="tool-definition-trust",
        reason=reason,
    )
    await _emit_security_decision(host, tool_call, security_decision)
    return ToolExecutionResult(
        content=f"操作被安全策略拒绝: {reason}",
        is_error=True,
        runtime=runtime,
        diagnostics={
            "source": descriptor.source.value,
            "runtime": runtime.value,
            "error_kind": "tool_definition_untrusted",
            "tool_definition_status": status.value,
            "security_decision": security_decision.decision_hash,
        },
    )


async def apply_action_approval(
    host: ToolTurnHostPort,
    action: ActionRequest,
    grant: ApprovalGrant,
    governance_decision: GovernanceDecision,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    runtime: ToolExecutionRuntime,
    context: ToolContext,
) -> tuple[Optional[ActionRequest], Optional[ToolExecutionResult]]:
    approved_action = replace(
        action,
        preview_id=grant.preview_id,
        preview_digest=grant.preview_digest,
        arguments_digest=grant.arguments_digest,
        environment_digest=grant.environment_digest,
        target_versions=dict(grant.target_versions),
        approval_grant_id=grant.grant_id,
        approval_scope=ApprovalScope(grant.scope).value,
        approval_expires_at=grant.expires_at,
    )
    workspace_root = approved_action.resource_scope.get("workspace_root")
    current_versions = file_target_versions(
        tuple(grant.target_versions),
        workspace_root=(
            Path(str(workspace_root)) if workspace_root else None),
    )
    validation = validate_approval_grant(
        grant,
        approved_action,
        current_versions=current_versions,
        actor_id=str(
            getattr(context.principal, "subject", "") or ""),
        tenant_id=str(
            getattr(context.principal, "tenant_id", "") or ""),
        principal_digest=context.principal_digest,
        policy_version=(
            governance_decision.security_decision.policy_version),
        delegation_id=context.delegation_id,
        delegation_digest=context.delegation_digest,
    )
    if validation.valid:
        return approved_action, None
    case_store = getattr(host, "approval_case_store", None)
    reapproval = getattr(case_store, "reapproval", None)
    if callable(reapproval):
        try:
            reapproval(grant.request_id, "; ".join(validation.errors))
        except KeyError:
            pass
    security_decision = _security_decision(
        governance_decision,
        tool_call,
        decision=SecurityDecisionValue.DENY,
        policy_id="approval-revalidation",
        approval_id=grant.request_id,
        reason="; ".join(validation.errors),
    )
    await _emit_security_decision(host, tool_call, security_decision)
    return None, ToolExecutionResult(
        content="审批已失效，请重新审批: " + "; ".join(validation.errors),
        is_error=True,
        runtime=runtime,
        diagnostics={
            "source": descriptor.source.value,
            "runtime": runtime.value,
            "error_kind": "approval_stale",
            "approval_grant_id": grant.grant_id,
            "security_decision": security_decision.decision_hash,
        },
    )


async def emit_authorized_action(
    host: ToolTurnHostPort,
    action: Optional[ActionRequest],
    security_decision: SecurityDecision,
    grant: Optional[ApprovalGrant],
) -> SecurityDecision:
    if grant is not None:
        security_decision = replace(
            security_decision,
            evidence={
                **dict(getattr(security_decision, "evidence", {})),
                "approval_grant": grant.to_dict(),
            },
        )
    if action is not None:
        await emit_action_state(
            host, action, ActionStatus.AUTHORIZED,
            detail={
                "approval_grant_id": (
                    grant.grant_id if grant is not None else ""),
                "approval_consumption_id": (
                    action.approval_consumption_id),
                "approval_scope": (
                    ApprovalScope(grant.scope).value
                    if grant is not None else ""),
            })
        if security_decision.approval_id:
            await host._emit(ApprovalResolved(
                request_id=security_decision.approval_id,
                decision="approved",
                tool_call_id=str(
                    action.metadata.get("tool_call_id") or ""),
                tool_name=action.capability_id,
                scope=(
                    ApprovalScope(grant.scope).value
                    if grant is not None else "action"),
                approver=grant.approver_id if grant is not None else "",
                reason=security_decision.reason,
                grant_id=grant.grant_id if grant is not None else "",
                expires_at=grant.expires_at if grant is not None else 0.0,
                revalidation="passed",
            ))
    return security_decision


def approval_consumption_store_for(policy: object) -> object:
    """Return the host's grant-consumption store.

    Composition configures a durable store on the approval policy; a host with
    no durable store (SDK embedding, test fixture) still has to enforce single
    use, so it falls back to the in-process registry instead of refusing every
    granted action.
    """
    store = getattr(policy, "approval_consumption_store", None)
    return store if store is not None else InMemoryApprovalGrantConsumptionStore()


async def reserve_approval_consumption(
    host: ToolTurnHostPort,
    action: ActionRequest,
    grant: Optional[ApprovalGrant],
    governance_decision: GovernanceDecision,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    runtime: ToolExecutionRuntime,
) -> tuple[Optional[ActionRequest], Optional[ToolExecutionResult]]:
    if grant is None or not grant.single_use:
        return action, None
    store = getattr(host, "approval_consumption_store", None)
    reserve = getattr(store, "reserve", None)
    if not callable(reserve):
        return await _approval_consumption_error(
            host,
            tool_call,
            descriptor,
            runtime,
            governance_decision,
            grant,
            "approval consumption store unavailable",
        )
    try:
        consumption = reserve(
            grant_id=grant.grant_id,
            case_id=grant.request_id,
            action_id=action.action_id,
            idempotency_key=action.idempotency_key,
            metadata={
                "tool_call_id": tool_call.id,
                "tool_name": tool_call.name,
                "capability_version": action.capability_version,
                "request_digest": action.arguments_digest,
            },
        )
    except (
        ApprovalConsumptionConflict,
        ApprovalConsumptionStoreError,
    ) as exc:
        return await _approval_consumption_error(
            host,
            tool_call,
            descriptor,
            runtime,
            governance_decision,
            grant,
            str(exc),
        )
    return replace(
        action,
        approval_consumption_id=str(consumption.consumption_id),
    ), None


async def settle_approval_consumption(
    host: ToolTurnHostPort,
    result: ToolExecutionResult,
) -> dict[str, object]:
    store = getattr(host, "approval_consumption_store", None)
    find = getattr(store, "for_action", None)
    settle = getattr(store, "settle", None)
    if (
        not result.action_id
        or not callable(find)
        or not callable(settle)
    ):
        return {}
    consumption = find(result.action_id)
    if consumption is None:
        return {}
    status = (
        ApprovalGrantConsumptionStatus.UNKNOWN_HOLD
        if (
            ActionResultStatus(result.status) is ActionResultStatus.UNKNOWN
            or (result.is_error and result.side_effect_observed)
        )
        else ApprovalGrantConsumptionStatus.RELEASED
        if result.is_error
        else ApprovalGrantConsumptionStatus.CONSUMED
    )
    try:
        updated = settle(
            consumption.grant_id,
            status=status,
            result_digest=hashlib.sha256(
                result.content.encode("utf-8")).hexdigest(),
            side_effect_status=(
                "unknown"
                if status is ApprovalGrantConsumptionStatus.UNKNOWN_HOLD
                else "not_applied" if result.is_error
                else "committed"
            ),
        )
        return cast(dict[str, object], updated.to_dict())
    except Exception as exc:
        return {
            "status": "settlement_error",
            "grant_id": consumption.grant_id,
            "consumption_id": consumption.consumption_id,
            "error_type": type(exc).__name__,
            "side_effect_status": "unknown",
        }


async def _approval_consumption_error(
    host: ToolTurnHostPort,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    runtime: ToolExecutionRuntime,
    governance_decision: GovernanceDecision,
    grant: ApprovalGrant,
    reason: str,
) -> tuple[None, ToolExecutionResult]:
    security_decision = _security_decision(
        governance_decision,
        tool_call,
        decision=SecurityDecisionValue.DENY,
        policy_id="approval-consumption",
        approval_id=grant.request_id,
        reason=reason,
    )
    await _emit_security_decision(host, tool_call, security_decision)
    return None, ToolExecutionResult(
        content=f"审批消费失败，已拒绝执行: {reason}",
        is_error=True,
        runtime=runtime,
        diagnostics={
            "source": descriptor.source.value,
            "runtime": runtime.value,
            "error_kind": "approval_consumption_failed",
            "approval_grant_id": grant.grant_id,
            "security_decision": security_decision.decision_hash,
        },
    )


def action_final_status(
    status: ActionResultStatus | str,
) -> ActionStatus:
    normalized = ActionResultStatus(status)
    return {
        ActionResultStatus.SUCCESS: ActionStatus.SUCCEEDED,
        ActionResultStatus.FAILURE: ActionStatus.FAILED,
        ActionResultStatus.PARTIAL: ActionStatus.PARTIAL,
        ActionResultStatus.ACCEPTED: ActionStatus.ACCEPTED,
        ActionResultStatus.WAITING_RESULT: ActionStatus.WAITING_RESULT,
        ActionResultStatus.CANCELLED: ActionStatus.CANCELLED,
        ActionResultStatus.UNKNOWN: ActionStatus.UNKNOWN,
    }[normalized]


class InMemoryApprovalGrantConsumptionStore:
    """Bounded, thread-safe, non-durable consumption registry."""

    durable = False

    def __init__(
        self,
        *,
        max_records: int = 4_096,
        stale_reservation_seconds: float = 3_600.0,
    ) -> None:
        self.max_records = max(1, int(max_records))
        self.stale_reservation_seconds = max(0.0, stale_reservation_seconds)
        self._lock = threading.RLock()
        self._records: dict[str, ApprovalGrantConsumption] = {}
        self._order: list[str] = []
        self.capacity_failures = 0
        self.evicted_reservations = 0

    # -- port --------------------------------------------------------------
    def reserve(
        self,
        *,
        grant_id: str,
        case_id: str,
        action_id: str,
        idempotency_key: str,
        metadata: Optional[Mapping[str, object]] = None,
    ) -> ApprovalGrantConsumption:
        key = str(grant_id or "")
        with self._lock:
            existing = self._records.get(key)
            if existing is not None:
                if (
                    existing.action_id == action_id
                    and existing.idempotency_key == idempotency_key
                ):
                    status = ApprovalGrantConsumptionStatus(existing.status)
                    if status is ApprovalGrantConsumptionStatus.RELEASED:
                        rebound = replace(
                            existing,
                            status=ApprovalGrantConsumptionStatus.RESERVED,
                            settled_at=None,
                            result_digest="",
                            side_effect_status="",
                        )
                        self._records[key] = rebound
                        return rebound
                    if status is ApprovalGrantConsumptionStatus.RESERVED:
                        raise ApprovalConsumptionConflict(
                            "approval grant 已被另一个执行占用")
                    if status in {
                        ApprovalGrantConsumptionStatus.CONSUMED,
                        ApprovalGrantConsumptionStatus.UNKNOWN_HOLD,
                    }:
                        raise ApprovalConsumptionConflict(
                            "approval grant 已完成或处于 unknown_hold")
                    return existing
                raise ApprovalConsumptionConflict(
                    "approval grant 已绑定其他 action/idempotency")
            record = ApprovalGrantConsumption(
                consumption_id="approval-consumption-" + hashlib.sha256(
                    f"{key}:{action_id}:{idempotency_key}".encode("utf-8")
                ).hexdigest()[:16],
                grant_id=key,
                case_id=case_id,
                action_id=action_id,
                idempotency_key=idempotency_key,
                metadata=dict(metadata or {}),
            )
            self._store(key, record)
            return record

    def settle(
        self,
        grant_id: str,
        *,
        status: ApprovalGrantConsumptionStatus | str,
        result_digest: str = "",
        side_effect_status: str = "",
    ) -> ApprovalGrantConsumption:
        key = str(grant_id or "")
        with self._lock:
            current = self._records.get(key)
            if current is None:
                raise KeyError(f"未知 approval consumption: {key}")
            selected = ApprovalGrantConsumptionStatus(status)
            if selected is ApprovalGrantConsumptionStatus.RESERVED:
                raise ApprovalConsumptionConflict(
                    "settle 不能把 approval consumption 重置为 reserved")
            current_status = ApprovalGrantConsumptionStatus(current.status)
            if current_status is not ApprovalGrantConsumptionStatus.RESERVED:
                if selected is current_status:
                    return current
                raise ApprovalConsumptionConflict(
                    "approval consumption 终态不可逆: "
                    f"{current_status.value} -> {selected.value}")
            updated = replace(
                current,
                status=selected,
                settled_at=time.time(),
                result_digest=result_digest or current.result_digest,
                side_effect_status=(
                    side_effect_status or current.side_effect_status),
            )
            self._records[key] = updated
            return updated

    def get(self, grant_id: str) -> ApprovalGrantConsumption | None:
        with self._lock:
            return self._records.get(str(grant_id or ""))

    def for_action(self, action_id: str) -> ApprovalGrantConsumption | None:
        target = str(action_id or "")
        if not target:
            return None
        with self._lock:
            for record in self._records.values():
                if record.action_id == target:
                    return record
        return None

    def stats(self) -> Mapping[str, object]:
        """只读指标：状态分布与容量压力（供 `/permissions` 等观测面使用）。"""
        with self._lock:
            counts: dict[str, int] = {}
            for record in self._records.values():
                key = ApprovalGrantConsumptionStatus(record.status).value
                counts[key] = counts.get(key, 0) + 1
            return {
                "durable": self.durable,
                "records": len(self._records),
                "reserved": counts.get("reserved", 0),
                "consumed": counts.get("consumed", 0),
                "released": counts.get("released", 0),
                "unknown_hold": counts.get("unknown_hold", 0),
                "capacity_failures": self.capacity_failures,
                "evicted_reservations": self.evicted_reservations,
            }

    # -- internals ---------------------------------------------------------
    def _store(self, key: str, record: ApprovalGrantConsumption) -> None:
        self._records[key] = record
        self._order.append(key)
        while len(self._records) > self.max_records:
            if not self._evict_one(protected=key):
                self.capacity_failures += 1
                # 退不回容量就只能拒绝新预留：静默放行等于把"只批准一次"
                # 变成"批准无数次"（AGENTS §2.7）。
                del self._records[key]
                self._order.remove(key)
                raise ApprovalConsumptionStoreError(
                    "approval consumption registry 已满且没有可回收的预留；"
                    f"max_records={self.max_records}，"
                    "已拒绝新的授权消费（fail-closed）")

    def _evict_one(self, *, protected: str = "") -> bool:
        """淘汰一条**可安全淘汰**的记录：只有超龄且未结算的预留。

        终态（CONSUMED / RELEASED / UNKNOWN_HOLD）是"这张授权已经被用掉"的
        证据，淘汰它会让同一张授权可以被再次消费。正在写入的这条记录
        （``protected``）永远不参与淘汰——否则刚预留就被自己回收了。
        """
        now = time.time()
        for index, candidate in enumerate(self._order):
            if candidate == protected:
                continue
            record = self._records.get(candidate)
            if record is None:
                continue
            status = ApprovalGrantConsumptionStatus(record.status)
            if status is not ApprovalGrantConsumptionStatus.RESERVED:
                continue
            age = now - float(record.reserved_at or 0.0)
            if age < self.stale_reservation_seconds:
                continue
            del self._order[index]
            self._records.pop(candidate, None)
            self.evicted_reservations += 1
            return True
        return False


__all__ = [
    "action_final_status",
    "apply_action_approval",
    "emit_authorized_action",
    "InMemoryApprovalGrantConsumptionStore",
    "approval_consumption_store_for",
    "reject_untrusted_definition",
    "reserve_approval_consumption",
    "settle_approval_consumption",
]
