"""权限模式策略表：可注册判定逻辑的守护测试。

覆盖三件事：
1. 默认表覆盖所有 ``PermissionMode``，循环顺序/别名/排名与历史行为一致；
2. 判定逻辑可以**注册替换**，不需要改 ``safety/policy.py`` 的分支代码
   （自定义闸门、取消自动批准、自定义契约文案）；
3. 同一张表同时决定子代理收窄与企业上限，两处排名不再分叉。
"""

import asyncio
from types import SimpleNamespace

import pytest

from krelcode.contracts.runtime_task import PermissionMode
from krelcode.contracts.security_modes import (
    DEFAULT_PERMISSION_MODES,
    ModeDescriptor,
    ModeToolFacts,
    PermissionModeTable,
    narrow_permission_mode,
    parse_permission_mode,
)
from krelcode.contracts.tool import RuntimeSnapshot, ToolDescriptor
from krelcode.core.messages import ToolCall
from krelcode.decision.enterprise.policy import EnterprisePolicy
from krelcode.contracts.safety import (
    ToolExposureSnapshot,
    build_mode_permission_contract,
)
from krelcode.execution.safety.policy import SandboxPolicy
from krelcode.execution.safety.runtime import RuntimePermissionManager
from krelcode.execution.safety.tool_context import ToolContext


class ScriptedApprover:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    async def __call__(self, tool_call, reason):
        self.calls.append((tool_call, reason))
        return self.answers.pop(0) if self.answers else "no"


class DenyEverythingGate:
    """测试用闸门：任何工具都拒绝，用来证明判定逻辑确实来自表。"""

    restricts_side_effects = True

    def deny_reason(self, facts: ModeToolFacts):
        return f"自定义闸门拒绝了 {facts.tool_name}"


def fake_loop(tmp_path, mode=PermissionMode.DEFAULT):
    ctx = ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(permission_mode=mode),
    )
    return SimpleNamespace(
        tool_context=ctx,
        _turn_tool_context=ctx,
        invalidate_tool_pool=lambda: None,
        sync_context_attachments=lambda **_: None,
    )


def context(tmp_path, mode, *, read_only):
    return ToolContext(
        workspace_root=tmp_path,
        runtime=RuntimeSnapshot(permission_mode=mode),
        tool_descriptor=ToolDescriptor(read_only=read_only),
    )


# -- 默认表 ------------------------------------------------------------------------

def test_default_table_covers_every_mode_and_keeps_cycle_order():
    assert DEFAULT_PERMISSION_MODES.cycle == (
        PermissionMode.DEFAULT,
        PermissionMode.PLAN,
        PermissionMode.READ_ONLY,
        PermissionMode.AUTO_APPROVE,
    )
    assert set(DEFAULT_PERMISSION_MODES.labels) == set(PermissionMode)
    assert all(DEFAULT_PERMISSION_MODES.labels.values())


@pytest.mark.parametrize("raw", [
    "read-only", "read_only", "READONLY", " read-only ",
    "auto", "autoapprove", "auto_approve", "auto-approve",
    "plan", "default",
])
def test_parse_accepts_documented_spellings(raw):
    assert parse_permission_mode(raw) in set(PermissionMode)


def test_parse_rejects_unknown_mode_and_lists_alternatives():
    with pytest.raises(ValueError) as excinfo:
        parse_permission_mode("yolo")
    message = str(excinfo.value)
    assert "未知权限模式" in message
    assert "read-only" in message and "auto-approve" in message


def test_table_requires_full_and_unique_coverage():
    with pytest.raises(ValueError):
        PermissionModeTable(entries=(
            DEFAULT_PERMISSION_MODES.descriptor(PermissionMode.DEFAULT),
        ))
    with pytest.raises(ValueError):
        PermissionModeTable(entries=(
            DEFAULT_PERMISSION_MODES.descriptor(PermissionMode.DEFAULT),
            DEFAULT_PERMISSION_MODES.descriptor(PermissionMode.DEFAULT),
            DEFAULT_PERMISSION_MODES.descriptor(PermissionMode.PLAN),
            DEFAULT_PERMISSION_MODES.descriptor(PermissionMode.READ_ONLY),
            DEFAULT_PERMISSION_MODES.descriptor(PermissionMode.AUTO_APPROVE),
        ))
    with pytest.raises(ValueError):
        DEFAULT_PERMISSION_MODES.register(
            DEFAULT_PERMISSION_MODES.descriptor(PermissionMode.READ_ONLY))

def test_register_replace_returns_new_table_and_keeps_original():
    sentinel = ModeDescriptor(
        mode=PermissionMode.READ_ONLY,
        label="只读（自定义）",
        rank=1,
        order=2,
        gate=DenyEverythingGate(),
        side_effect_policy="custom policy text",
    )
    custom = DEFAULT_PERMISSION_MODES.register(sentinel, replace=True)

    assert custom.descriptor(PermissionMode.READ_ONLY).label == "只读（自定义）"
    assert DEFAULT_PERMISSION_MODES.descriptor(
        PermissionMode.READ_ONLY).label == "只读"
    assert custom is not DEFAULT_PERMISSION_MODES


# -- 判定逻辑可注册 ------------------------------------------------------------------

def test_registered_gate_replaces_policy_branching(tmp_path):
    gate_table = DEFAULT_PERMISSION_MODES.register(
        ModeDescriptor(
            mode=PermissionMode.READ_ONLY,
            label="只读",
            rank=1,
            order=2,
            gate=DenyEverythingGate(),
        ),
        replace=True,
    )
    # 默认表：只读模式下读工具放行
    default_policy = SandboxPolicy(workspace_root=tmp_path)
    read_ctx = context(tmp_path, PermissionMode.READ_ONLY, read_only=True)
    allowed = asyncio.run(default_policy.check(
        ToolCall("c1", "read_file", {"path": "a.txt"}), read_ctx))
    assert allowed.allowed is True

    # 注册自定义闸门后：同一调用被表拒绝，policy.py 未改一行
    custom_policy = SandboxPolicy(workspace_root=tmp_path, mode_table=gate_table)
    denied = asyncio.run(custom_policy.check(
        ToolCall("c2", "read_file", {"path": "a.txt"}), read_ctx))
    assert denied.allowed is False
    assert "自定义闸门拒绝了 read_file" in denied.reason


def test_registered_mode_can_disable_auto_approval(tmp_path):
    manual_table = DEFAULT_PERMISSION_MODES.register(
        ModeDescriptor(
            mode=PermissionMode.AUTO_APPROVE,
            label="全自动批准",
            rank=3,
            order=3,
            auto_approves_ask=False,
        ),
        replace=True,
    )
    approver = ScriptedApprover("yes")
    policy = SandboxPolicy(
        approver=approver, workspace_root=tmp_path, mode_table=manual_table)
    ctx = context(tmp_path, PermissionMode.AUTO_APPROVE, read_only=False)

    decision = asyncio.run(policy.check(
        ToolCall("c1", "run_command", {"command": "make"}), ctx))

    assert decision.allowed is True
    assert len(approver.calls) == 1  # 不再自动批准，改为真的询问


def test_registered_text_drives_mode_permission_contract():
    custom = DEFAULT_PERMISSION_MODES.register(
        ModeDescriptor(
            mode=PermissionMode.PLAN,
            label="Plan",
            rank=0,
            order=1,
            gate=DEFAULT_PERMISSION_MODES.descriptor(
                PermissionMode.PLAN).gate,
            side_effect_policy="custom plan text",
            plan_behavior="custom plan gate",
        ),
        replace=True,
    )
    snapshot = RuntimeSnapshot(permission_mode=PermissionMode.PLAN)
    value = build_mode_permission_contract(
        snapshot, ToolExposureSnapshot(), mode_table=custom)

    assert value.side_effect_policy == "custom plan text"
    assert value.plan_behavior == "custom plan gate"


# -- 单一排名：子代理收窄与企业上限 ------------------------------------------------

def test_rank_is_shared_by_subagent_narrowing_and_enterprise_ceiling():
    # PLAN 比 READ_ONLY 更严（额外带 plan 审批门）：父边界只读时请求 plan 得到 plan
    assert narrow_permission_mode(
        PermissionMode.READ_ONLY, PermissionMode.PLAN) is PermissionMode.PLAN
    policy = EnterprisePolicy.from_mapping(
        {
            "enabled": True,
            "organization": "acme",
            "max_permission_mode": "read-only",
        })
    assert policy.clamp_permission_mode(PermissionMode.PLAN) is PermissionMode.PLAN
    assert policy.clamp_permission_mode(PermissionMode.DEFAULT) is (
        PermissionMode.READ_ONLY)
    assert policy.clamp_permission_mode("auto_approve") is PermissionMode.READ_ONLY


def test_narrowing_never_loosens_the_parent_boundary():
    assert narrow_permission_mode(
        PermissionMode.PLAN, PermissionMode.AUTO_APPROVE) is PermissionMode.PLAN
    assert narrow_permission_mode(
        PermissionMode.DEFAULT, PermissionMode.READ_ONLY) is PermissionMode.READ_ONLY


class _StructuralGate:
    """只满足 ModeToolGate 结构（不继承），用于确认注册表接受鸭子类型。"""

    restricts_side_effects = False

    def deny_reason(self, facts: ModeToolFacts):
        return None


def test_table_accepts_structurally_typed_gates(tmp_path):
    structural = DEFAULT_PERMISSION_MODES.register(
        ModeDescriptor(
            mode=PermissionMode.DEFAULT,
            label="默认",
            rank=2,
            order=0,
            gate=_StructuralGate(),
        ),
        replace=True,
    )
    policy = SandboxPolicy(workspace_root=tmp_path, mode_table=structural)
    ctx = context(tmp_path, PermissionMode.DEFAULT, read_only=False)
    decision = asyncio.run(policy.check(
        ToolCall("c1", "write_file", {"path": "a.txt", "content": "x"}), ctx))
    assert decision.allowed is True


def test_cycle_order_comes_from_the_registered_table(tmp_path):
    custom = DEFAULT_PERMISSION_MODES.register(
        ModeDescriptor(
            mode=PermissionMode.PLAN,
            label="自定义计划",
            rank=0,
            order=99,
            gate=DEFAULT_PERMISSION_MODES.descriptor(PermissionMode.PLAN).gate,
        ),
        replace=True,
    )
    manager = RuntimePermissionManager(fake_loop(tmp_path), mode_table=custom)

    # 默认表的顺序是 DEFAULT -> PLAN；把 PLAN 排到最后后，下一次切换是 READ_ONLY。
    assert custom.cycle == (
        PermissionMode.DEFAULT,
        PermissionMode.READ_ONLY,
        PermissionMode.AUTO_APPROVE,
        PermissionMode.PLAN,
    )
    assert manager.cycle_mode() is PermissionMode.READ_ONLY
    assert "自定义计划" in "\n".join(manager.mode_lines())
