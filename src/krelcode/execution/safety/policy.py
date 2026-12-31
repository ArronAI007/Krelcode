"""ApprovalPolicy 端口与实现。

- AllowAllPolicy：全放行（--no-sandbox / 测试用）
- SandboxPolicy（Step 6）：
  · 只读工具直接放行；文件写工具已被工作区路径约束兜底，放行
  · run_command 走 core.commands 风险分级：DENY 拒绝 / ALLOW 放行 / ASK 审批
  · ASK 的执行（审计入档 → 快捷放行 → 交互签发）在 ``approval_execution.py``
  · 未知工具保守 ASK

本模块只负责"要不要问"，不负责"怎么问"。
"""

from __future__ import annotations

import fnmatch
from dataclasses import replace
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Optional, Protocol, cast

from krelcode.core.events import EventBus
from krelcode.core.messages import ToolCall
from krelcode.core.secret_guard import classify_secret_path
from krelcode.contracts.approval_case import ApprovalCaseStorePort
from krelcode.contracts.approval_consumption import ApprovalGrantConsumptionStorePort
from krelcode.contracts.governance import SecurityDecisionValue
from krelcode.contracts.security_modes import DEFAULT_PERMISSION_MODES, ModeToolFacts, PermissionModeTable
from krelcode.contracts.tool import local_read_only_tool, LEGACY_NETWORK_TOOLS, ToolContext
from .approval_execution import (
    ApprovalExecutor,
    ApprovalRequest,
    Approver,
    AskBypass,
    ManagedPolicyPort,
)
from krelcode.core.commands import RISK_ALLOW, RISK_DENY, classify_command
from krelcode.contracts.safety import restricts_to_local_read_only
from krelcode.contracts.approvals import ALLOW, ApprovalPolicy, Decision, deny
from .rules import AllowRules, RuleDecision, RuleKind, RuleMatch


class AllowAllPolicy:
    """显式关闭安全策略时使用的全放行实现（--no-sandbox / 测试）。"""

    async def check(self, tool_call: ToolCall, ctx: ToolContext) -> Decision:
        return ALLOW


# 工具风险分类（descriptor 缺失时的兼容兜底；正常路径优先使用工具描述符）。
READONLY_TOOLS = {
    "read_file", "grep", "glob",
    "find_refs", "repo_map", "code_impact", "asset_catalog", "check_syntax",
    "ask_user", "update_plan", "job_output", "job_list",
    "list_skills", "load_skill", "list_skill_resources", "read_skill_resource",
    "skill", "agent_read", "web_fetch", "web_search",
}
WORKSPACE_WRITE_TOOLS = {"write_file", "edit_file"}
SHELL_TOOLS = {"run_command", "run_skill_script", "job_start", "code_execute"}
JOB_CONTROL_TOOLS = {"job_kill"}

class ToolPermissionPolicy:
    """Tool authorization/approval policy; execution isolation lives elsewhere."""

    def __init__(
        self,
        approver: Optional[Approver] = None,
        rules_path: Optional[Path] = None,
        bus: Optional[EventBus] = None,
        auto_approve: bool = False,
        workspace_root: Optional[Path] = None,
        review_writes: bool = False,
        managed_policy: Optional[ManagedPolicyPort] = None,
        approval_case_store: Optional[ApprovalCaseStorePort] = None,
        approval_consumption_store: Optional[
            ApprovalGrantConsumptionStorePort
        ] = None,
        mode_table: Optional[PermissionModeTable] = None,
    ) -> None:
        self.approver = approver
        self.rules = AllowRules(
            rules_path,
            workspace_root=workspace_root,
        )
        self.auto_approve = auto_approve
        self.review_writes = bool(review_writes)
        # An optional LocalPolicy-like object.  It is checked before
        # user allow rules and before every auto-approval path.
        self.managed_policy = managed_policy
        self.approval_case_store = approval_case_store
        self.approval_consumption_store = approval_consumption_store
        # 权限模式语义的唯一来源；默认表等价于历史行为，宿主可注入扩展表。
        self.mode_table = mode_table or DEFAULT_PERMISSION_MODES
        # ASK 的执行（审计入档 / 快捷放行 / 交互签发）整体移出本类。
        self.approvals = ApprovalExecutor(
            approver=approver,
            rules=self.rules,
            bus=bus,
            case_store=approval_case_store,
            auto_approve=self.auto_approve,
            managed_policy=managed_policy,
            mode_table=self.mode_table,
        )

    @property
    def bus(self) -> Optional[EventBus]:
        """事件总线由执行器持有；属性保留是为了让宿主继续 ``policy.bus = loop.bus``。"""
        return self.approvals.bus

    @bus.setter
    def bus(self, value: Optional[EventBus]) -> None:
        self.approvals.bus = value

    async def check(self, tool_call: ToolCall, ctx: ToolContext) -> Decision:
        name = tool_call.name
        if self.managed_policy is not None:
            reason = self.managed_policy.deny_tool_reason(
                tool_call, ctx.workspace_root)
            if reason:
                return deny(reason)
        governance = ctx.governance_decision
        if (
            governance is not None
            and governance.security_decision.decision
            is SecurityDecisionValue.REQUIRE_APPROVAL
        ):
            return await self._ask(
                tool_call,
                governance.security_decision.reason
                or "AgentContract 要求人工审批",
                ctx=ctx,
                bypass=AskBypass.FORCE_HUMAN,
            )
        descriptor = ctx.tool_descriptor
        local_read_only = bool(
            descriptor is not None
            and local_read_only_tool(descriptor.source, descriptor.read_only)
        )
        rule_match = _combine_rule_matches(
            self.rules.evaluate_tool(name),
            self.rules.evaluate_paths(_tool_paths(tool_call.arguments)),
        )
        matched_rule_ids = (
            (rule_match.rule.id,) if rule_match is not None else ()
        )
        if rule_match is not None and rule_match.decision is RuleDecision.DENY:
            return deny(
                f"权限规则拒绝: {rule_match.reason}",
                matched_rule_ids=matched_rule_ids,
            )

        if restricts_to_local_read_only(ctx.runtime, mode_table=self.mode_table):
            facts = ModeToolFacts(
                tool_name=name,
                mode=ctx.runtime.permission_mode,
                read_only=bool(local_read_only or name in READONLY_TOOLS),
                # 描述符是权威来源；名单只覆盖尚未声明 network_access 的存量工具。
                network=bool(
                    (descriptor is not None and descriptor.network_access)
                    or name in LEGACY_NETWORK_TOOLS
                ),
            )
            reason = self.mode_table.restrict_reason(facts.mode, facts)
            if reason is None and (facts.network or not facts.read_only):
                # run_mode=REVIEW：约束与只读模式一致，但不是权限模式语义。
                reason = (
                    "review 运行模式禁止有副作用的工具（含网络）"
                    f": {name}"
                )
            if reason is not None:
                return deny(reason)

        if local_read_only or name in READONLY_TOOLS:
            if rule_match is not None and rule_match.decision is RuleDecision.ASK:
                return await self._ask(
                    tool_call, rule_match.reason, ctx=ctx,
                    bypass=AskBypass.FORCE_HUMAN,
                    matched_rule_ids=matched_rule_ids)
            return replace(ALLOW, matched_rule_ids=matched_rule_ids)

        if name in WORKSPACE_WRITE_TOOLS:
            if rule_match is not None and rule_match.decision is RuleDecision.ASK:
                return await self._ask(
                    tool_call, rule_match.reason, ctx=ctx,
                    bypass=AskBypass.FORCE_HUMAN,
                    matched_rule_ids=matched_rule_ids)
            protected = classify_protected_path(
                str(tool_call.arguments.get("path", "")), ctx.workspace_root)
            if protected:
                return await self._ask(
                    tool_call, f"写入受保护路径（{protected}）", ctx=ctx,
                    matched_rule_ids=matched_rule_ids)
            if rule_match is not None and rule_match.decision is RuleDecision.ALLOW:
                return Decision(
                    True, rule_match.reason,
                    matched_rule_ids=matched_rule_ids)
            if self.review_writes and self.approver is not None:
                return await self._ask(
                    tool_call,
                    "REPL diff review: 文件内容变更需要先审阅再写入",
                    ctx=ctx,
                    matched_rule_ids=matched_rule_ids,
                )
            return replace(ALLOW, matched_rule_ids=matched_rule_ids)

        if name in SHELL_TOOLS:
            return await self._check_command(tool_call, ctx, rule_match)

        if name in JOB_CONTROL_TOOLS:
            if rule_match is not None and rule_match.decision is RuleDecision.ASK:
                return await self._ask(
                    tool_call, rule_match.reason, ctx=ctx,
                    bypass=AskBypass.FORCE_HUMAN,
                    matched_rule_ids=matched_rule_ids)
            return Decision(
                True,
                rule_match.reason if rule_match else "受管后台任务控制",
                matched_rule_ids=matched_rule_ids,
            )

        # 未知/未来新工具：显式 allow 才能免审批，其他情况保守 ASK。
        if rule_match is not None and rule_match.decision is RuleDecision.ALLOW:
            return Decision(
                True, rule_match.reason,
                matched_rule_ids=matched_rule_ids)
        reason = (
            rule_match.reason
            if rule_match is not None
            else f"未分级工具 {name}，保守请求审批"
        )
        return await self._ask(
            tool_call, reason, ctx=ctx,
            # 命中显式 ask 规则时跳过旧版 allow 规则，避免被历史规则翻盘。
            bypass=(
                AskBypass.FORCE_HUMAN
                if rule_match is not None
                else AskBypass.NONE),
            matched_rule_ids=matched_rule_ids,
        )

    async def _check_command(
        self,
        tool_call: ToolCall,
        ctx: ToolContext,
        rule_match: Optional[RuleMatch] = None,
    ) -> Decision:
        if tool_call.name == "run_skill_script":
            script = str(tool_call.arguments.get("script", ""))
            raw_args = tool_call.arguments.get("args") or []
            suffix = " ".join(str(a) for a in raw_args) if isinstance(raw_args, list) else ""
            command = f"skill-script {script} {suffix}".strip()
        elif tool_call.name == "code_execute":
            command = "code-execute {} {}".format(
                str(tool_call.arguments.get("language") or "python"),
                str(tool_call.arguments.get("filename") or ""),
            ).strip()
        else:
            command = str(tool_call.arguments.get("command", ""))
        if tool_call.name == "job_start" and not command.strip():
            return deny("job_start 缺少 command")
        command_match = _combine_rule_matches(
            rule_match, self.rules.evaluate_command(command))
        matched_rule_ids = (
            (command_match.rule.id,) if command_match is not None else ()
        )
        if command_match is not None and command_match.decision is RuleDecision.DENY:
            return deny(
                f"权限规则拒绝: {command_match.reason}",
                matched_rule_ids=matched_rule_ids,
            )

        sandbox = getattr(ctx, "sandbox", None)
        process_platform = getattr(sandbox, "process_platform", None)
        shell_dialect = getattr(process_platform, "shell_dialect", "posix")
        risk, reason = classify_command(command, shell_dialect=shell_dialect)
        if risk == RISK_DENY:
            return deny(reason)
        preflight = (
            self._sandbox_preflight_denial(tool_call, command, ctx)
            if tool_call.name in {"run_command", "job_start"} else ""
        )
        if command_match is not None:
            if command_match.decision is RuleDecision.ASK:
                if preflight:
                    return deny(
                        f"Sandbox 将拒绝该命令，无需审批: {preflight}",
                        matched_rule_ids=matched_rule_ids,
                    )
                return await self._ask(
                    tool_call,
                    f"{command_match.reason}；风险：{reason}",
                    command=command,
                    ctx=ctx,
                    bypass=AskBypass.FORCE_HUMAN,
                    matched_rule_ids=matched_rule_ids,
                )
            if command_match.decision is RuleDecision.ALLOW:
                # A legacy /allow <program> rule is deliberately broad.  It
                # must not bypass risk classification for interpreters,
                # package managers or other non-read-only commands.
                broad_program_allow = (
                    command_match.legacy
                    and command_match.rule.kind is RuleKind.COMMAND_PROGRAM
                )
                if broad_program_allow and risk != RISK_ALLOW:
                    if preflight:
                        return deny(
                            f"Sandbox 将拒绝该命令，无需审批: {preflight}",
                            matched_rule_ids=matched_rule_ids,
                        )
                    return await self._ask(
                        tool_call,
                        f"程序级 allow 规则不能免审批高风险命令；风险：{reason}",
                        command=command,
                        ctx=ctx,
                        bypass=AskBypass.FORCE_HUMAN,
                        matched_rule_ids=matched_rule_ids,
                    )
                return Decision(
                    True, command_match.reason,
                    matched_rule_ids=matched_rule_ids)
        if risk == RISK_ALLOW:
            return ALLOW
        if preflight:
            return deny(f"Sandbox 将拒绝该命令，无需审批: {preflight}")
        return await self._ask(
            tool_call,
            reason,
            command=command,
            ctx=ctx,
            matched_rule_ids=matched_rule_ids,
        )

    def _sandbox_preflight_denial(
        self,
        tool_call: ToolCall,
        command: str,
        ctx: ToolContext,
    ) -> str:
        sandbox = getattr(ctx, "sandbox", None)
        audit = getattr(sandbox, "audit_command", None)
        if not callable(audit):
            return ""
        raw_profile = str(
            tool_call.arguments.get("sandbox_permission") or "auto"
        ).strip().lower()
        profile = None if raw_profile in {"", "auto"} else raw_profile
        try:
            violation = audit(
                command,
                ctx.workspace_root,
                permission_profile=profile,
                capability_grant=getattr(
                    getattr(ctx, "runtime", None),
                    "capability_grant",
                    None,
                ),
            )
        except Exception:
            return ""
        if not violation:
            return ""
        text = str(violation)
        if any(marker in text for marker in (
            "敏感路径", "路径越出 Sandbox 允许范围",
            "glob 展开越出", "硬链接",
        )):
            return text
        return ""

    async def _ask(
        self,
        tool_call: ToolCall,
        reason: str,
        *,
        ctx: ToolContext,
        command: Optional[str] = None,
        bypass: AskBypass = AskBypass.NONE,
        matched_rule_ids: tuple[str, ...] = (),
    ) -> Decision:
        """交给执行器：审计入档 → 快捷放行 → 交互签发。

        ``ctx`` 必填：没有运行时上下文就没有审计与等待事件，这类调用应当直接失败，
        而不是"跳过记账但照样放行"。
        """
        return await self.approvals.request(ApprovalRequest(
            tool_call=tool_call,
            reason=reason,
            ctx=ctx,
            command=command,
            bypass=bypass,
            matched_rule_ids=matched_rule_ids,
        ))


class LocalGuardPolicy:
    """Delegate normal approval while enforcing local/managed policy first.

    This wrapper is used for ``--no-sandbox`` too: disabling the local
    Sandbox must never disable local policy restrictions.
    """

    def __init__(
        self, inner: ApprovalPolicy, managed_policy: ManagedPolicyPort,
    ) -> None:
        self.inner = inner
        self.managed_policy = managed_policy

    @property
    def approval_case_store(self) -> Optional[ApprovalCaseStorePort]:
        return getattr(self.inner, "approval_case_store", None)

    @property
    def approval_consumption_store(
        self,
    ) -> Optional[ApprovalGrantConsumptionStorePort]:
        return getattr(self.inner, "approval_consumption_store", None)

    def __getattr__(self, name: str) -> object:
        # Keep diagnostics and legacy policy attributes (review_writes,
        # auto_approve, rules) observable without weakening the guard.
        return getattr(self.inner, name)

    async def check(self, tool_call: ToolCall, ctx: ToolContext) -> Decision:
        reason = self.managed_policy.deny_tool_reason(
            tool_call, ctx.workspace_root)
        if reason:
            return deny(reason)
        return await self.inner.check(tool_call, ctx)


class ManualApprovalPolicy:
    """L3 策略降级：所有工具动作都必须经过人工确认（fail-closed）。"""

    def __init__(self, inner: ApprovalPolicy) -> None:
        self.inner = inner

    @property
    def approval_case_store(self) -> Optional[ApprovalCaseStorePort]:
        return getattr(self.inner, "approval_case_store", None)

    @property
    def approval_consumption_store(
        self,
    ) -> Optional[ApprovalGrantConsumptionStorePort]:
        return getattr(self.inner, "approval_consumption_store", None)

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)

    async def check(self, tool_call: ToolCall, ctx: ToolContext) -> Decision:
        decision = await self.inner.check(tool_call, ctx)
        if not decision.allowed:
            return decision
        if getattr(decision, "grant", None) is not None:
            return decision
        ask = getattr(self.inner, "_ask", None)
        if not callable(ask):
            return deny(
                "降级人工确认模式需要交互审批器，但当前审批策略不支持 ASK")
        ask_approval = cast(
            Callable[..., Awaitable[Decision]], ask)
        return await ask_approval(
            tool_call,
            "系统处于降级人工确认模式，所有工具执行都必须人工批准",
            ctx=ctx,
            bypass=AskBypass.FORCE_HUMAN,
        )


def _tool_paths(arguments: Mapping[str, object]) -> tuple[str, ...]:
    """提取需要参与路径规则匹配的参数；未知工具也使用同一安全边界。"""
    values: list[str] = []
    for key in ("path", "file_path"):
        value = arguments.get(key)
        if value not in (None, ""):
            values.append(str(value))
    return tuple(values)


def _combine_rule_matches(
    *matches: Optional[RuleMatch],
) -> Optional[RuleMatch]:
    for decision in (RuleDecision.DENY, RuleDecision.ASK, RuleDecision.ALLOW):
        for match in matches:
            if match is not None and match.decision is decision:
                return match
    return None


# ---------------------------------------------------------------------------
# 受保护路径（写保护 → ASK；非交互场景 fail-closed 拒绝）
# ---------------------------------------------------------------------------

# glob 同时匹配「相对工作区路径」与「文件基名」
PROTECTED_GLOBS = (
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx",
    "id_rsa*", "id_ed25519*", "secrets.*", "credentials*",
    ".npmrc", ".netrc", ".pgpass", ".htpasswd",
    # agent 自身的配置：防 LLM 篡改配置注入 hooks / 改 provider 外传数据
    "krelcode.toml", "krelcode.local.toml",
)
# 目录级保护（路径中任一段命中即保护）：
# - .git：仓库内部（hooks/config 可执行任意代码）
# - .krelcode：审批白名单、检查点、会话、hook 运行时状态——防自我提权与痕迹篡改
PROTECTED_DIRS = (".git", ".krelcode")


def classify_protected_path(raw_path: str, workspace_root: Path) -> Optional[str]:
    """目标路径若受保护，返回原因字符串；否则 None。纯路径计算，不触网。"""
    if not raw_path.strip():
        return None
    root = Path(workspace_root)
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        rel = candidate.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        rel = candidate.as_posix()  # 解析失败（如指向工作区外）用字面路径判断
    parts = rel.split("/")
    for part in parts:
        if part in PROTECTED_DIRS:
            return f"{part}/ 目录（agent/仓库内部状态）"
    base = parts[-1]
    for pattern in PROTECTED_GLOBS:
        if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(base, pattern):
            return f"敏感文件模式 {pattern}"
    secret_category = classify_secret_path(raw_path, workspace_root)
    if secret_category is not None:
        return f"凭据文件（{secret_category}）"
    return None


# Compatibility: this class has always represented authorization/approval,
# not the execution sandbox itself.
SandboxPolicy = ToolPermissionPolicy
