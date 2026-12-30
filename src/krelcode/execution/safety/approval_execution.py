"""把一次 ASK 变成 `Decision` 的执行器。

`ToolPermissionPolicy` 负责**判定**"要不要问"，本模块负责**把问题问出去并记账**：
审计入档 → 快捷放行（旧规则 / 自动批准）→ 交互签发（事件、等待、授权、消费）。

拆开的理由是原来的 `_ask` 一个函数 238 行、10 个调用点、两个布尔开关，同时承担策略
判断与 IO 编排；任何新增放行来源都要往里塞分支。现在：

- 策略层只用 ``AskBypass`` 表达"要不要绕过"，不再传两个互相耦合的布尔；
- 审计入档在 ``request()`` 的第一步发生，任何后续分支（含异常）都不会漏记案例；
- ``ctx`` 是必填的：没有运行时上下文就没有审计，这类调用必须显式失败而不是静默放行。
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable, Optional, Protocol, Union

from krelcode.contracts.approvals import ActionApprovalRequest, ApprovalGrant, ApprovalScope
from krelcode.contracts.approval_case import ApprovalCase, ApprovalCaseStorePort
from krelcode.contracts.loop import WaitCondition, WaitKind
from krelcode.contracts.security_modes import DEFAULT_PERMISSION_MODES, PermissionModeTable
from krelcode.core.events import ApprovalRequested, EventBus
from krelcode.core.messages import ToolCall
from krelcode.contracts.tool import ToolContext
from .approval_context import (
    build_action_approval_request,
    grant_approval,
)
from krelcode.core.fsutils import file_target_versions
from krelcode.contracts.approvals import Decision, deny, with_rule_ids
from .rules import AllowRules

__all__ = [
    "ApprovalExecutor",
    "ApprovalRequest",
    "Approver",
    "AskBypass",
    "ManagedPolicyPort",
]

# approver：async (tool_call, reason) -> "yes" | "no" | "always"
Approver = Callable[[ToolCall, str], Union[str, Awaitable[str]]]


class ManagedPolicyPort(Protocol):
    """Managed/local policy surface enforced before local approval."""

    @property
    def allow_auto_approve(self) -> bool: ...

    def deny_tool_reason(
        self,
        tool_call: ToolCall,
        workspace_root: Path,
    ) -> Optional[str]: ...


class AskBypass(str, Enum):
    """ASK 阶段允许的旁路，取代原来的 ``ignore_rules`` + ``force_approval`` 布尔组合。"""

    #: 正常路径：旧版 allow 规则与自动批准都可以生效。
    NONE = "none"
    #: 强制人工：显式 ask 规则、受管策略或治理要求已经裁决，跳过旧规则与自动批准。
    FORCE_HUMAN = "force-human"


@dataclass(frozen=True)
class ApprovalRequest:
    """一次 ASK 的全部输入（纯数据，不持有策略状态）。"""

    tool_call: ToolCall
    reason: str
    ctx: ToolContext
    command: Optional[str] = None
    bypass: AskBypass = AskBypass.NONE
    matched_rule_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Audit:
    """审计入档结果：请求指纹与（可选的）审批案例。"""

    action_request: ActionApprovalRequest
    case: Optional[ApprovalCase]


class ApprovalExecutor:
    """执行一次 ASK：审计入档 → 快捷放行 → 交互签发。"""

    def __init__(
        self,
        *,
        approver: Optional[Approver],
        rules: AllowRules,
        bus: Optional[EventBus] = None,
        case_store: Optional[ApprovalCaseStorePort] = None,
        auto_approve: bool = False,
        managed_policy: Optional[ManagedPolicyPort] = None,
        mode_table: PermissionModeTable = DEFAULT_PERMISSION_MODES,
    ) -> None:
        self.approver = approver
        self.rules = rules
        self.bus = bus
        self.case_store = case_store
        self.auto_approve = auto_approve
        self.managed_policy = managed_policy
        self.mode_table = mode_table

    async def request(self, request: ApprovalRequest) -> Decision:
        audit = self._intake(request)
        shortcut = self._shortcut(request, audit)
        if shortcut is not None:
            return shortcut
        return await self._interact(request, audit)

    # -- 1 审计入档 ---------------------------------------------------------
    def _intake(self, request: ApprovalRequest) -> _Audit:
        """先落盘再谈放行：任何后续分支都不会漏记审批案例。"""
        tool_call = request.tool_call
        ctx = request.ctx
        action_request = build_action_approval_request(
            tool_call, ctx, request.reason)
        case = None
        if self.case_store is not None:
            case = self.case_store.create(
                action_request,
                principal_digest=ctx.principal_digest,
                delegation_id=ctx.delegation_id,
                delegation_digest=ctx.delegation_digest,
            )
        return _Audit(action_request=action_request, case=case)

    # -- 2 快捷放行 ---------------------------------------------------------
    def _shortcut(
        self,
        request: ApprovalRequest,
        audit: _Audit,
    ) -> Optional[Decision]:
        reason = request.reason
        if (
            request.bypass is AskBypass.NONE
            and request.command is not None
            and self.rules.matches(request.command)
        ):
            return with_rule_ids(
                Decision(True, f"命中已存 allow 规则: {reason}", "stored-allow-rule"),
                ("stored-allow-rule",),
            )
        if request.bypass is AskBypass.FORCE_HUMAN:
            return None
        if self.managed_policy is not None and not self.managed_policy.allow_auto_approve:
            return None
        runtime_auto = self.mode_table.auto_approves_ask(
            request.ctx.runtime.permission_mode)
        if not (self.auto_approve or runtime_auto):
            return None
        source = "运行时权限模式" if runtime_auto else "--auto-approve"
        grant = grant_approval(
            audit.action_request,
            approver_id=f"policy:{source}",
            scope=ApprovalScope.ONCE,
            metadata={"reason": reason},
        )
        self._approve_case(audit, grant)
        return with_rule_ids(
            Decision(
                True, f"{source}自动批准: {reason}", "auto-approval", grant=grant),
            request.matched_rule_ids,
        )

    # -- 3 交互签发 ---------------------------------------------------------
    async def _interact(self, request: ApprovalRequest, audit: _Audit) -> Decision:
        tool_call = request.tool_call
        ctx = request.ctx
        reason = request.reason
        approval_id = str(tool_call.id or "").strip()
        if audit.case is not None and audit.case.expired():
            self._deny_case(audit, "approval request expired")
            return with_rule_ids(deny(
                "审批请求已过期",
                policy_id="interactive-approval",
                approval_id=approval_id,
            ), request.matched_rule_ids)
        if self.bus is not None:
            await self.bus.emit(ApprovalRequested(
                tool_call,
                reason,
                request_id=approval_id,
                approval_request={
                    **audit.action_request.to_dict(),
                    **(
                        {"approval_case_id": audit.case.case_id}
                        if audit.case is not None else {}
                    ),
                },
            ))
        await ctx.emit_waiting(WaitCondition(
            kind=WaitKind.APPROVAL,
            request_id=approval_id,
            reason=reason,
            metadata=(
                {"approval_case_id": audit.case.case_id}
                if audit.case is not None else {}
            ),
        ))
        try:
            answer = await self._ask_human(request, audit)
            if answer is None:
                self._deny_case(audit, "no interactive approver")
                return with_rule_ids(deny(
                    f"非交互模式且无审批器，已拒绝（{reason}）",
                    policy_id="interactive-approval",
                    approval_id=approval_id,
                ), request.matched_rule_ids)
            if self._stale_targets(request, audit):
                self._mark_reapproval(audit)
                return with_rule_ids(deny(
                    "审批期间目标对象版本发生变化，请重新审批",
                    policy_id="interactive-approval",
                    approval_id=approval_id,
                ), request.matched_rule_ids)
            if answer == "always":
                if request.command is not None:
                    self.rules.add(request.command)
                return self._grant(
                    request, audit, approval_id,
                    scope=ApprovalScope.ACTION_CLASS,
                    label="用户批准（always）",
                    answer=answer,
                )
            if answer == "yes":
                return self._grant(
                    request, audit, approval_id,
                    scope=ApprovalScope.ONCE,
                    label="用户批准",
                    answer=answer,
                )
            self._deny_case(audit, "approver denied")
            return with_rule_ids(deny(
                f"用户拒绝（{reason}）",
                policy_id="interactive-approval",
                approval_id=approval_id,
            ), request.matched_rule_ids)
        except BaseException:
            self._deny_case(audit, "approval interaction failed")
            raise
        finally:
            await ctx.emit_resumed(approval_id)

    async def _ask_human(
        self,
        request: ApprovalRequest,
        audit: _Audit,
    ) -> Optional[str]:
        """返回 "yes"/"no"/"always"；无审批器时返回 None（调用方 fail-closed）。"""
        if self.approver is None:
            return None
        structured = getattr(
            getattr(self.approver, "__self__", None), "request_action", None)
        if callable(structured):
            answer = structured(
                request.tool_call, request.reason, audit.action_request)
        else:
            answer = self.approver(request.tool_call, request.reason)
        if inspect.isawaitable(answer):
            answer = await answer
        return str(answer)

    def _stale_targets(self, request: ApprovalRequest, audit: _Audit) -> bool:
        expected = dict(audit.action_request.preview.target_versions)
        actual = file_target_versions(
            tuple(expected), workspace_root=request.ctx.workspace_root)
        return expected != actual

    # -- 4 签发与案例状态 ---------------------------------------------------
    def _grant(
        self,
        request: ApprovalRequest,
        audit: _Audit,
        approval_id: str,
        *,
        scope: ApprovalScope,
        label: str,
        answer: str,
    ) -> Decision:
        grant = grant_approval(
            audit.action_request,
            approver_id="interactive-user",
            scope=scope,
            metadata={"reason": request.reason, "answer": answer},
        )
        self._approve_case(audit, grant)
        return Decision(
            True, f"{label}: {request.reason}", "interactive-approval",
            approval_id, grant,
            matched_rule_ids=request.matched_rule_ids,
        )

    def _approve_case(self, audit: _Audit, grant: ApprovalGrant) -> None:
        if audit.case is not None and self.case_store is not None:
            self.case_store.approve(audit.case.case_id, grant)

    def _deny_case(self, audit: _Audit, reason: str) -> None:
        if audit.case is None or self.case_store is None:
            return
        current = self.case_store.get(audit.case.case_id)
        if current is not None and current.terminal:
            return
        self.case_store.deny(audit.case.case_id, reason)

    def _mark_reapproval(self, audit: _Audit) -> None:
        if audit.case is not None and self.case_store is not None:
            self.case_store.reapproval(
                audit.case.case_id, "target versions changed during approval")
