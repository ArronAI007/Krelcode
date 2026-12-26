"""ASK 执行器：审计入档、旁路枚举与 fail-closed 形状守护。

三个不可退化的性质：
1. **审计先于放行**：只要配置了审批案例 store，任何 ASK（含自动批准、无审批器拒绝、
   交互异常）都必须留下案例；不存在"跳过记账但仍然放行"的路径。
2. **上下文必填**：没有 `ToolContext` 就没有审计与等待事件，这类调用必须直接失败。
3. **旁路显式**：是否跳过旧版 allow 规则与自动批准由 ``AskBypass`` 枚举表达，
   不再靠两个互相耦合的布尔开关。
"""

import asyncio
import dataclasses
import inspect

import pytest

from krelcode.contracts.approval_case import ApprovalCaseStatus
from krelcode.contracts.tool import PermissionMode
from krelcode.core.messages import ToolCall
from krelcode.execution.safety.approval_execution import ApprovalExecutor, ApprovalRequest, AskBypass
from krelcode.execution.safety.policy import SandboxPolicy
from krelcode.execution.safety.rules import AllowRules
from krelcode.execution.safety.tool_context import ToolContext


class RecordingCaseStore:
    """最小可观察的案例存储：只记录状态迁移，不落盘。"""

    def __init__(self):
        self.created = []
        self.transitions = []

    def create(self, request, *, principal_digest="", delegation_id="",
               delegation_digest=""):
        case = _Case(f"case-{len(self.created)}", request)
        self.created.append(case)
        return case

    def get(self, case_id):
        return next((c for c in self.created if c.case_id == case_id), None)

    def list_all(self):
        return tuple(self.created)

    def approve(self, case_id, grant):
        return self._move(case_id, ApprovalCaseStatus.APPROVED, "approved")

    def deny(self, case_id, reason):
        return self._move(case_id, ApprovalCaseStatus.DENIED, reason)

    def expire(self, case_id):
        return self._move(case_id, ApprovalCaseStatus.EXPIRED, "expired")

    def reapproval(self, case_id, reason):
        return self._move(case_id, ApprovalCaseStatus.REAPPROVAL, reason)

    def record_resume_failure(self, case_id):
        self.transitions.append((case_id, "resume-failed"))

    def _move(self, case_id, status, reason):
        case = self.get(case_id)
        assert case is not None, case_id
        case.status = status
        self.transitions.append((case_id, reason))
        return case


class _Case:
    def __init__(self, case_id, request):
        self.case_id = case_id
        self.request = request
        self.status = ApprovalCaseStatus.PENDING

    @property
    def terminal(self):
        return self.status in {
            ApprovalCaseStatus.APPROVED,
            ApprovalCaseStatus.DENIED,
            ApprovalCaseStatus.EXPIRED,
        }

    def expired(self):
        return self.status is ApprovalCaseStatus.EXPIRED


class Approver:
    def __init__(self, answer="yes", *, raises=None):
        self.answer = answer
        self.raises = raises
        self.calls = 0

    async def __call__(self, tool_call, reason):
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        return self.answer


class BlockingManagedPolicy:
    allow_auto_approve = False

    def deny_tool_reason(self, tool_call, workspace_root):
        return None


def run(coro):
    return asyncio.run(coro)


def context(tmp_path):
    return ToolContext(workspace_root=tmp_path)


def write_call(call_id="c1"):
    return ToolCall(call_id, "write_file", {"path": "notes.txt", "content": "x"})


def ask(policy, tmp_path, *, bypass=AskBypass.NONE, call_id="c1", command=None):
    return run(policy.approvals.request(_request(
        tmp_path, bypass=bypass, call_id=call_id, command=command)))


def _request(tmp_path, *, bypass, call_id, command):
    return ApprovalRequest(
        tool_call=write_call(call_id),
        reason="test ask",
        ctx=context(tmp_path),
        command=command,
        bypass=bypass,
    )


# -- 1. 审计先于放行 -------------------------------------------------------------

def test_every_ask_records_an_approval_case(tmp_path):
    store = RecordingCaseStore()
    policy = SandboxPolicy(
        approver=Approver("yes"), workspace_root=tmp_path,
        approval_case_store=store)

    decision = ask(policy, tmp_path)

    assert decision.allowed is True
    assert len(store.created) == 1
    assert store.created[0].status is ApprovalCaseStatus.APPROVED
    assert decision.grant is not None


def test_auto_approved_ask_still_records_the_case(tmp_path):
    store = RecordingCaseStore()
    policy = SandboxPolicy(
        auto_approve=True, workspace_root=tmp_path, approval_case_store=store)

    decision = ask(policy, tmp_path)

    assert decision.allowed is True
    assert decision.policy_id == "auto-approval"
    assert len(store.created) == 1
    assert store.created[0].status is ApprovalCaseStatus.APPROVED


def test_missing_approver_records_case_and_denies(tmp_path):
    store = RecordingCaseStore()
    policy = SandboxPolicy(workspace_root=tmp_path, approval_case_store=store)

    decision = ask(policy, tmp_path)

    assert decision.allowed is False
    assert "非交互模式且无审批器" in decision.reason
    assert [case.status for case in store.created] == [ApprovalCaseStatus.DENIED]


def test_approver_failure_records_case_and_propagates(tmp_path):
    store = RecordingCaseStore()
    policy = SandboxPolicy(
        approver=Approver(raises=RuntimeError("terminal died")),
        workspace_root=tmp_path,
        approval_case_store=store,
    )

    with pytest.raises(RuntimeError):
        ask(policy, tmp_path)

    assert [case.status for case in store.created] == [ApprovalCaseStatus.DENIED]
    assert store.transitions[-1][1] == "approval interaction failed"


# -- 2. 上下文必填 ----------------------------------------------------------------

def test_ask_requires_a_runtime_context(tmp_path):
    parameters = inspect.signature(SandboxPolicy._ask).parameters
    ctx_parameter = parameters["ctx"]
    assert ctx_parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert ctx_parameter.default is inspect.Parameter.empty, (
        "ctx 必须必填：缺少上下文时不得跳过审计仍然放行")

    ctx_field = next(
        item for item in dataclasses.fields(ApprovalRequest)
        if item.name == "ctx")
    assert ctx_field.default is dataclasses.MISSING
    assert ctx_field.default_factory is dataclasses.MISSING
    assert SandboxPolicy(workspace_root=tmp_path).approvals is not None


# -- 3. 旁路显式 ----------------------------------------------------------------

def test_force_human_bypass_skips_stored_rules(tmp_path):
    rules = AllowRules(tmp_path / "rules.json", workspace_root=tmp_path)
    rules.add("make")
    executor = ApprovalExecutor(approver=None, rules=rules)

    request = ApprovalRequest(
        tool_call=ToolCall("c1", "run_command", {"command": "make"}),
        reason="test",
        ctx=context(tmp_path),
        command="make",
        bypass=AskBypass.FORCE_HUMAN,
    )

    decision = run(executor.request(request))

    assert decision.allowed is False


def test_stored_rule_still_short_circuits_normal_ask(tmp_path):
    rules = AllowRules(tmp_path / "rules.json", workspace_root=tmp_path)
    rules.add("make")
    executor = ApprovalExecutor(approver=None, rules=rules)

    decision = run(executor.request(ApprovalRequest(
        tool_call=ToolCall("c1", "run_command", {"command": "make"}),
        reason="test",
        ctx=context(tmp_path),
        command="make",
    )))

    assert decision.allowed is True
    assert decision.policy_id == "stored-allow-rule"


def test_force_human_bypass_skips_runtime_auto_approval(tmp_path):
    executor = ApprovalExecutor(approver=Approver("no"), rules=AllowRules(None))
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=_runtime(PermissionMode.AUTO_APPROVE),
    )
    decision = run(executor.request(ApprovalRequest(
        tool_call=write_call(),
        reason="test",
        ctx=ctx,
        bypass=AskBypass.FORCE_HUMAN,
    )))

    assert decision.allowed is False


def test_managed_policy_can_disable_every_auto_approval(tmp_path):
    executor = ApprovalExecutor(
        approver=None,
        rules=AllowRules(None),
        auto_approve=True,
        managed_policy=BlockingManagedPolicy(),
    )
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=_runtime(PermissionMode.AUTO_APPROVE),
    )
    decision = run(executor.request(ApprovalRequest(
        tool_call=write_call(), reason="test", ctx=ctx)))

    assert decision.allowed is False


def _runtime(mode):
    from krelcode.contracts.tool import RuntimeSnapshot

    return RuntimeSnapshot(permission_mode=mode)
