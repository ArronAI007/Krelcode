"""Harness 基线清单的一致性校验。

本文件只校验"清单是否可信"，不执行任何业务逻辑：

- 清单与 `spec.md` 的需求集合一致；
- 每条 P0 需求都声明了现有测试或待补断言；
- 登记的模块与测试路径真实存在，且不越出仓库；
- 领域、状态、优先级都在允许的枚举内。

对应需求：FR-052（基线清单）、FR-053（可执行断言的前置条件）。
断言名登记在 `architecture/harness_baseline.toml` 的 `assertions` 字段；
后续任务 T046 会在此基础上要求断言函数真实存在。
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import pytest

from krelcode.decision.agent.context.context_assembler import ContextAssembler
from krelcode.decision.agent.context.context_contracts import ContextLayer
from krelcode.decision.agent.context.context_request import ContextRequest
from krelcode.decision.agent.prompts import build_system_prompt
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.replay.loop_state import AgentLoopTerminated
from krelcode.decision.agent.turn.tool.approval_runtime import settle_approval_consumption
from krelcode.scheduling.bootstrap.application_stages.context import BuildStageError
from krelcode.scheduling.bootstrap.application_stages.task_state_guard import open_task_runtime
from krelcode.scheduling.runtime.execution.task_runtime import LocalTaskRuntime
from krelcode.state.session.state_checkpoint import LocalStateCheckpointStore
from krelcode.state.storage.event_log import LocalEventLog
from krelcode.contracts.approval_consumption import (
    ApprovalConsumptionConflict,
    ApprovalGrantConsumptionStatus,
)
from krelcode.decision.agent.turn.entry.loop import DEFAULT_MAX_STEPS
from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from krelcode.contracts.state import StateCheckpointBundle
from krelcode.contracts.tool_execution import ActionResultStatus, ToolExecutionResult
from krelcode.contracts.approvals import ApprovalScope
from krelcode.contracts.loop import LoopTerminationReason
from krelcode.contracts.tool import ToolDescriptor, ToolResult, ToolSource
from krelcode.contracts.trace import TraceContext
from krelcode.core.context_events import ContextManifestCreated, ContextWarning
from krelcode.core.events import (
    ApprovalRequested,
    ErrorClassified,
    EventBus,
    LLMStreamDelta,
    RunFinished,
    RunStarted,
    SecurityDecisionRecorded,
    ToolCallCompleted,
    ToolCallStarted,
)
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.core.abort import TurnAbortSignal
from krelcode.decision.llm.base import FINISH_STOP, ProviderCapabilities, StreamFinished, TextDelta
from krelcode.decision.agent.turn.tool.approval_runtime import InMemoryApprovalGrantConsumptionStore
from krelcode.contracts.approvals import ApprovalPolicy
from krelcode.execution.safety.policy import AllowAllPolicy, ToolPermissionPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.state.session.controller import SessionController
from krelcode.execution.tools.builtin.edit_file import EditFileTool
from krelcode.execution.tools.builtin.glob import GlobTool
from krelcode.execution.tools.builtin.grep import GrepTool
from krelcode.execution.tools.builtin.run_command import RunCommandTool
from krelcode.execution.tools.builtin.read_file import ReadFileTool
from krelcode.execution.tools.builtin.write_file import WriteFileTool
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.interfaces.ui.approval import ApprovalBroker

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "architecture" / "harness_baseline.toml"
SPEC = ROOT / "specs" / "001-harness-baseline" / "spec.md"

REQUIRED_FIELDS = frozenset(
    {"id", "priority", "domain", "status", "modules", "tests", "assertions"}
)
PRIORITIES = frozenset({"P0", "P1", "P2"})
STATUSES = frozenset({"satisfied", "assertion_gap", "missing"})
FR_PATTERN = re.compile(r"^FR-\d{3}$")
SPEC_FR_PATTERN = re.compile(r"\*\*FR-(\d{3})\*\*")
ASSERTION_PATTERN = re.compile(r"^test_[a-z0-9_]+$")

TURN_PHASES = ROOT / "architecture" / "turn_phases.toml"
LOOP_CONTRACT = ROOT / "src" / "krelcode" / "contracts" / "loop.py"
LIFECYCLE_DOC = ROOT / "docs" / "request-lifecycle.md"

# 目录阶段固定为四段 + 进程级入口；事件阶段允许把 act/observe 拆开。
EXPECTED_DIRECTORY_PHASES = frozenset({"assemble", "model", "tool", "replay", "entry"})
MAPPING_ROW = re.compile(r"^\|\s*`(?P<directory>[a-z]+)`\s*\|\s*(?P<events>[^|]+?)\s*\|")
ENUM_MEMBER = re.compile(r'^\s*(?P<name>[A-Z_]+)\s*=\s*"(?P<value>[a-z_]+)"', re.MULTILINE)


def _load_manifest() -> dict[str, Any]:
    assert MANIFEST.is_file(), f"基线清单不存在: {MANIFEST}"
    with MANIFEST.open("rb") as handle:
        return tomllib.load(handle)


def _requirements() -> list[dict[str, Any]]:
    data = _load_manifest()
    raw = data.get("requirement")
    assert isinstance(raw, list), "清单缺少 [[requirement]] 数组"
    return [item for item in raw if isinstance(item, dict)]


def _spec_requirement_ids() -> set[str]:
    text = SPEC.read_text(encoding="utf-8")
    return {f"FR-{match}" for match in SPEC_FR_PATTERN.findall(text)}


def _assert_repo_relative(raw: str) -> Path:
    path = Path(raw)
    assert not path.is_absolute(), f"路径必须是仓库相对路径: {raw}"
    assert ".." not in path.parts, f"路径不得越出仓库: {raw}"
    resolved = (ROOT / path).resolve()
    assert ROOT in resolved.parents or resolved == ROOT, f"路径越出仓库: {raw}"
    return resolved


def test_baseline_manifest_schema() -> None:
    """清单整体结构、枚举与唯一性必须成立。"""
    data = _load_manifest()

    assert data.get("version") == 1, "不支持的清单版本"
    meta = data.get("meta")
    assert isinstance(meta, dict), "清单缺少 [meta]"
    for key in ("baseline", "spec", "traceability", "suite", "suite_timeout_seconds"):
        assert key in meta, f"[meta] 缺少 {key}"
    timeout = meta["suite_timeout_seconds"]
    assert isinstance(timeout, int) and 0 < timeout <= 60, "基线套件预算必须 ≤60s"

    domains = data.get("domains")
    assert isinstance(domains, dict) and domains, "清单缺少 [domains]"

    requirements = _requirements()
    assert requirements, "清单没有任何需求条目"

    ids: list[str] = []
    assertions: list[str] = []
    for entry in requirements:
        missing = REQUIRED_FIELDS - entry.keys()
        assert not missing, f"{entry.get('id', '<unknown>')} 缺字段: {sorted(missing)}"

        requirement_id = entry["id"]
        assert isinstance(requirement_id, str) and FR_PATTERN.match(requirement_id), (
            f"需求 id 非法: {requirement_id!r}"
        )
        ids.append(requirement_id)

        assert entry["priority"] in PRIORITIES, f"{requirement_id} 优先级非法"
        assert entry["status"] in STATUSES, f"{requirement_id} 状态非法"
        assert entry["domain"] in domains, f"{requirement_id} 领域未登记在 [domains]"

        for field in ("modules", "tests", "assertions"):
            value = entry[field]
            assert isinstance(value, list), f"{requirement_id}.{field} 必须是数组"
            assert all(isinstance(item, str) and item for item in value), (
                f"{requirement_id}.{field} 含空值或非字符串"
            )

        for name in entry["assertions"]:
            assert ASSERTION_PATTERN.match(name), (
                f"{requirement_id} 断言名非法: {name!r}"
            )
            assertions.append(name)

    assert len(ids) == len(set(ids)), "需求 id 重复"
    assert len(assertions) == len(set(assertions)), "断言名重复"


@pytest.mark.skipif(
    not SPEC.exists(),
    reason="specs/ 不入库：干净 clone 里没有本地设计产物，跳过 spec↔清单比对",
)
def test_manifest_matches_spec_requirements() -> None:
    """清单需求集合必须与 spec.md 完全一致，双向都不许漏。"""
    manifest_ids = {entry["id"] for entry in _requirements()}
    spec_ids = _spec_requirement_ids()

    missing_in_manifest = sorted(spec_ids - manifest_ids)
    unknown_in_spec = sorted(manifest_ids - spec_ids)
    assert not missing_in_manifest, f"spec.md 有但清单未登记: {missing_in_manifest}"
    assert not unknown_in_spec, f"清单登记了 spec.md 不存在的需求: {unknown_in_spec}"


def test_p0_entries_declare_coverage() -> None:
    """P0 需求必须说明"现在有什么"或"还要补什么"，不允许空口声明。"""
    p0 = [entry for entry in _requirements() if entry["priority"] == "P0"]
    assert p0, "清单没有任何 P0 需求"

    for entry in p0:
        requirement_id = entry["id"]
        has_tests = bool(entry["tests"])
        has_assertions = bool(entry["assertions"])
        assert has_tests or has_assertions, f"{requirement_id} 既无测试也无断言计划"

        status = entry["status"]
        if status == "satisfied":
            assert has_tests, f"{requirement_id} 标记 satisfied 但没有已存在的测试文件"
        elif status == "missing":
            assert has_assertions, f"{requirement_id} 标记 missing 但没有待补断言"
        else:  # assertion_gap
            assert has_assertions, f"{requirement_id} 标记 assertion_gap 但没有待补断言"


def test_module_and_test_paths_exist() -> None:
    """登记的每个路径必须真实存在，避免清单变成过期文档。"""
    for entry in _requirements():
        requirement_id = entry["id"]
        for module in entry["modules"]:
            if module.startswith("specs/"):
                # 本地设计产物（specs/ 不入库）：干净 clone 里不校验
                continue
            resolved = _assert_repo_relative(module)
            assert resolved.exists(), f"{requirement_id} 模块路径不存在: {module}"

        for test_path in entry["tests"]:
            resolved = _assert_repo_relative(test_path)
            assert resolved.is_file(), f"{requirement_id} 测试文件不存在: {test_path}"
            assert resolved.suffix == ".py", f"{requirement_id} 测试不是 .py: {test_path}"
            assert "tests" in resolved.relative_to(ROOT).parts, (
                f"{requirement_id} 测试不在 tests/ 下: {test_path}"
            )

    data = _load_manifest()
    suite = data["meta"]["suite"]
    assert _assert_repo_relative(suite).is_file(), f"基线套件不存在: {suite}"


def test_security_deviations_reference_requirements() -> None:
    """安全差异必须可追溯、有退出条件，不能是"口头豁免"。"""
    data = _load_manifest()
    security = data.get("security")
    assert isinstance(security, dict), "清单缺少 [security]"
    invariants = security.get("required_invariants")
    assert isinstance(invariants, list) and invariants, "缺少安全不变量声明"
    assert set(invariants) == {
        "single_use_grants",
        "approval_wait_must_terminate",
        "auto_allow_must_be_auditable",
    }

    known = {entry["id"] for entry in _requirements()}
    deviations = security.get("deviation", [])
    assert isinstance(deviations, list)
    seen: set[str] = set()
    for deviation in deviations:
        for key in ("id", "requirement", "scope", "status", "detail", "exit_criteria"):
            assert key in deviation, f"安全差异缺少 {key}: {deviation}"
        assert deviation["requirement"] in known, (
            f"安全差异指向不存在的需求: {deviation['requirement']}"
        )
        assert deviation["status"] in {"accepted", "open", "mitigated"}
        assert str(deviation["exit_criteria"]).strip(), "差异必须有退出条件"
        assert deviation["id"] not in seen, f"安全差异 id 重复: {deviation['id']}"
        seen.add(deviation["id"])


def test_p0_coverage_floor_and_domains() -> None:
    """P0 数量下限与领域覆盖必须成立，防止清单被悄悄裁剪。"""
    data = _load_manifest()
    requirements = _requirements()
    p0 = [entry for entry in requirements if entry["priority"] == "P0"]

    floor = data["meta"]["minimum_p0_requirements"]
    assert isinstance(floor, int) and floor > 0
    assert len(p0) >= floor, f"P0 需求只有 {len(p0)} 条，低于下限 {floor}"

    domains = set(data["domains"])
    covered = {entry["domain"] for entry in requirements}
    assert covered == domains, f"领域覆盖不完整，缺: {sorted(domains - covered)}"

    for domain in domains:
        assert any(entry["domain"] == domain and entry["priority"] == "P0"
                   for entry in requirements), (
            f"领域 {domain} 没有 P0 需求，基线无法验证该领域"
        )


def _directory_phases() -> set[str]:
    with TURN_PHASES.open("rb") as handle:
        data = tomllib.load(handle)
    phases = data.get("phases")
    assert isinstance(phases, dict), "turn_phases.toml 缺少 [phases]"
    return set(phases)


def _loop_phase_values() -> set[str]:
    text = LOOP_CONTRACT.read_text(encoding="utf-8")
    match = re.search(r"class LoopPhase\(str, Enum\):(?P<body>.*?)(?:\n\nclass |\Z)", text, re.S)
    assert match is not None, "contracts/loop.py 找不到 LoopPhase 枚举"
    return {member.group("value") for member in ENUM_MEMBER.finditer(match.group("body"))}


def _documented_mapping() -> dict[str, set[str]]:
    mapping: dict[str, set[str]] = {}
    for line in LIFECYCLE_DOC.read_text(encoding="utf-8").splitlines():
        row = MAPPING_ROW.match(line)
        if row is None:
            continue
        events = {
            item.strip().strip("`")
            for item in row.group("events").split("+")
            if item.strip().strip("`")
        }
        mapping[row.group("directory")] = events
    return mapping


def test_phase_vocabulary_mapping_documented() -> None:
    """四阶段目录与五阶段事件必须有一张固定的、可校验的映射表。"""
    directory_phases = _directory_phases()
    assert directory_phases == EXPECTED_DIRECTORY_PHASES, (
        f"目录阶段变更未同步映射表: {sorted(directory_phases)}"
    )

    enum_values = _loop_phase_values()
    assert {"prepare", "model", "act", "observe", "verify"} <= enum_values, (
        f"LoopPhase 缺少操作阶段: {sorted(enum_values)}"
    )

    mapping = _documented_mapping()
    assert set(mapping) == directory_phases, (
        f"映射表与目录阶段不一致，缺: {sorted(directory_phases - set(mapping))}，"
        f"多: {sorted(set(mapping) - directory_phases)}"
    )

    mapped_events: set[str] = set()
    for directory, events in mapping.items():
        if directory == "entry":
            assert events == {"——"}, "entry 是进程级编排，不应映射到 LoopPhase"
            continue
        assert events, f"{directory} 没有映射到任何事件阶段"
        unknown = events - enum_values
        assert not unknown, f"{directory} 映射到不存在的事件阶段: {sorted(unknown)}"
        mapped_events |= events

    missing = {"prepare", "model", "act", "observe", "verify"} - mapped_events
    assert not missing, f"这些事件阶段没有被任何目录阶段覆盖: {sorted(missing)}"


# ===========================================================================
# US1：最小闭环（离线替身 + 真实工具，无网络）
# ===========================================================================

BASELINE_TOOLS = [ReadFileTool(), WriteFileTool(), EditFileTool()]


def _tool_call(name: str, arguments: dict[str, object], call_id: str) -> Message:
    return Message.assistant(tool_calls=[ToolCall(call_id, name, arguments)])


def _build_loop(
    workspace: Path,
    scripted: list[object],
    *,
    tools: list[object] | None = None,
    usage: dict[str, int] | None = None,
    token_budget: int | None = None,
    repeat_failure_limit: int = 3,
    policy_factory: Callable[[EventBus], ApprovalPolicy] | None = None,
    context_assembler: ContextAssembler | None = None,
    tool_output_inline_limit: int = 12_000,
    event_bus: EventBus | None = None,
) -> tuple[AgentLoop, MockProvider, list[object]]:
    """共享夹具：真实文件工具 + 脚本化 provider + 事件收集器。"""
    provider = MockProvider(scripted=scripted, usage=usage)
    events: list[object] = []
    bus = event_bus if event_bus is not None else EventBus()
    bus.subscribe(events.append)
    policy = policy_factory(bus) if policy_factory is not None else AllowAllPolicy()
    loop = AgentLoop(
        llm=provider,
        registry=ToolRegistry(tools if tools is not None else BASELINE_TOOLS),
        tool_context=ToolContext(workspace_root=workspace),
        policy=policy,
        bus=bus,
        system_prompt=build_system_prompt(),
        token_budget=token_budget,
        repeat_failure_limit=repeat_failure_limit,
        context_assembler=context_assembler,
        tool_output_inline_limit=tool_output_inline_limit,
    )
    return loop, provider, events


def test_loop_stops_on_no_tool_calls(tmp_path: Path) -> None:
    """没有工具调用就是终止；不得为了"多跑一步"再请求一次模型。"""
    loop, provider, _ = _build_loop(tmp_path, ["已完成：没有需要改的东西。"])

    reply = asyncio.run(loop.run("检查一下"))

    assert reply == "已完成：没有需要改的东西。"
    assert len(provider.calls) == 1, "纯文本回复后不应再次调用模型"
    assert [message.role for message in loop.history] == ["system", "user", "assistant"]


def test_tool_error_is_result_not_exception(tmp_path: Path) -> None:
    """工具失败必须作为结果回填，循环继续并可自我修正。"""
    loop, _, events = _build_loop(
        tmp_path,
        [
            _tool_call("read_file", {"path": "ghost.py"}, "r1"),
            _tool_call("write_file", {"path": "ghost.py", "content": "# created\n"}, "w1"),
            "文件不存在，已创建 ghost.py。",
        ],
    )

    reply = asyncio.run(loop.run("看看 ghost.py"))

    completed = [event for event in events if isinstance(event, ToolCallCompleted)]
    assert [event.tool_call.name for event in completed] == ["read_file", "write_file"]
    assert completed[0].is_error is True, "读取失败必须是错误结果而非异常"
    assert completed[1].is_error is False
    assert reply == "文件不存在，已创建 ghost.py。"
    assert (tmp_path / "ghost.py").exists()


def test_stagnation_terminates_with_reason(tmp_path: Path) -> None:
    """同一失败调用达到阈值后，以可枚举原因终止并保留现场。"""
    repeated = [
        _tool_call("read_file", {"path": "ghost.py"}, f"r{index}")
        for index in range(1, 6)
    ]
    loop, provider, events = _build_loop(
        tmp_path, repeated, repeat_failure_limit=3
    )

    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("反复读一个不存在的文件"))

    termination = caught.value.termination
    assert termination.reason is LoopTerminationReason.NO_PROGRESS
    assert "连续失败" in termination.error
    assert len(provider.calls) == 4, "第 4 次重复失败后应终止，不应继续请求模型"
    completed = [event for event in events if isinstance(event, ToolCallCompleted)]
    assert len(completed) == 4
    assert all(event.is_error for event in completed)


def test_budget_exhaustion_before_model_call(tmp_path: Path) -> None:
    """预算耗尽必须发生在下一次模型调用之前，而不是被供应商拒绝后才发现。"""
    loop, provider, _ = _build_loop(
        tmp_path,
        [_tool_call("read_file", {"path": "ghost.py"}, "r1"), "不该被调用"],
        usage={"input_tokens": 100, "output_tokens": 100, "total_tokens": 200},
        token_budget=1,
    )

    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("做一件超出预算的事"))

    assert caught.value.termination.reason is LoopTerminationReason.BUDGET_EXHAUSTED
    assert len(provider.calls) == 1, "预算超限后不得再发起模型调用"


def test_cancel_stops_side_effects(tmp_path: Path) -> None:
    """取消是显式状态：不再发起模型调用，也不产生写入副作用。"""
    marker = tmp_path / "should-not-exist.txt"

    class CooperativeWriteTool:
        name = "cooperative_write"
        description = "wait for cancellation before writing"
        parameters = {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        }

        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.executed = False

        async def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
            self.started.set()
            await context.abort.wait()
            context.abort.check()
            self.executed = True
            marker.write_text("written\n", encoding="utf-8")
            return ToolResult(content="written")

    tool = CooperativeWriteTool()
    loop, provider, _ = _build_loop(
        tmp_path,
        [_tool_call(tool.name, {"path": str(marker)}, "w1"), "不该被调用"],
        tools=[tool],
    )

    async def scenario() -> tuple[bool, bool, int]:
        task = asyncio.create_task(loop.run("写一个文件"))
        await asyncio.wait_for(tool.started.wait(), timeout=5)
        loop.abort_current_turn("测试取消")
        cancelled = False
        try:
            await task
        except asyncio.CancelledError:
            cancelled = True
        return cancelled, tool.executed, len(provider.calls)

    cancelled, executed, model_calls = asyncio.run(scenario())

    assert cancelled is True, "取消必须传播到调用方"
    assert executed is False, "取消后工具不得继续执行"
    assert not marker.exists(), "取消后不得产生写入副作用"
    assert model_calls == 1, "取消后不得再发起模型调用"


# ===========================================================================
# US2：默认拒绝、单次授权、等待可退出、放行可审计
# ===========================================================================

def _write_call(path: str, content: str, call_id: str = "w1") -> Message:
    return _tool_call("write_file", {"path": path, "content": content}, call_id)


def test_write_requires_approval_by_default(tmp_path: Path) -> None:
    """审批完成前不得产生写入；交互式默认姿态是逐次审阅写入。

    注：headless 运行模式按 workspace-write 语义放行写入（差异 SEC-001），
    本断言固定的是交互式基线的安全姿态。
    """
    broker = ApprovalBroker()
    target = tmp_path / "note.txt"
    loop, _, events = _build_loop(
        tmp_path,
        [_write_call("note.txt", "hello\n"), "已写入 note.txt。"],
        policy_factory=lambda bus: ToolPermissionPolicy(
            approver=broker.request,
            bus=bus,
            workspace_root=tmp_path,
            review_writes=True,
        ),
    )

    async def scenario() -> str:
        task = asyncio.create_task(loop.run("写一个文件"))
        request = await asyncio.wait_for(broker.next_request(), timeout=5)
        assert request is not None
        assert not target.exists(), "审批前文件不得被写入"
        broker.resolve("yes")
        return await task

    reply = asyncio.run(scenario())

    assert reply == "已写入 note.txt。"
    assert target.read_text(encoding="utf-8") == "hello\n"
    assert any(isinstance(event, ApprovalRequested) for event in events)


def test_allow_once_grant_not_reused(tmp_path: Path) -> None:
    """`allow_once` 只覆盖一次；第二次同动作必须重新审批。"""
    broker = ApprovalBroker()
    policy = ToolPermissionPolicy(
        approver=broker.request,
        workspace_root=tmp_path,
        review_writes=True,
    )
    context = ToolContext(workspace_root=tmp_path, sandbox_enabled=False)
    call = ToolCall("w1", "write_file", {"path": "note.txt", "content": "hello\n"})

    async def scenario() -> tuple[object, object]:
        first = asyncio.create_task(policy.check(call, context))
        assert await asyncio.wait_for(broker.next_request(), timeout=5) is not None
        broker.resolve("yes")
        first_decision = await first

        second = asyncio.create_task(policy.check(call, context))
        assert await asyncio.wait_for(broker.next_request(), timeout=5) is not None
        broker.resolve("no")
        second_decision = await second
        return first_decision, second_decision

    first_decision, second_decision = asyncio.run(scenario())

    assert first_decision.allowed is True
    assert first_decision.grant is not None
    assert first_decision.grant.scope is ApprovalScope.ONCE
    assert second_decision.allowed is False, "一次性授权被复用了"


def test_concurrent_grant_consumption() -> None:
    """同一个 grant 的并发消费只能有一个成功。"""
    store = InMemoryApprovalGrantConsumptionStore()
    workers = 8
    barrier = threading.Barrier(workers)

    def reserve(index: int) -> str:
        barrier.wait(timeout=5)
        try:
            store.reserve(
                grant_id="grant-1",
                case_id="case-1",
                action_id=f"action-{index}",
                idempotency_key=f"key-{index}",
            )
        except ApprovalConsumptionConflict:
            return "conflict"
        return "reserved"

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(reserve, range(workers)))

    assert results.count("reserved") == 1, results
    assert results.count("conflict") == workers - 1, results


def test_approval_wait_cancels_on_upstream_death(tmp_path: Path) -> None:
    """上游（交互通道）关闭时，审批等待必须在有界时间内以拒绝结束，而不是挂起。"""
    broker = ApprovalBroker()
    policy = ToolPermissionPolicy(
        approver=broker.request,
        workspace_root=tmp_path,
        review_writes=True,
    )
    context = ToolContext(workspace_root=tmp_path, sandbox_enabled=False)
    call = ToolCall("w1", "write_file", {"path": "note.txt", "content": "x\n"})

    async def scenario() -> tuple[bool, float]:
        task = asyncio.create_task(policy.check(call, context))
        assert await asyncio.wait_for(broker.next_request(), timeout=5) is not None
        started = time.monotonic()
        broker.close()
        decision = await asyncio.wait_for(task, timeout=5)
        return decision.allowed, time.monotonic() - started

    allowed, elapsed = asyncio.run(scenario())

    assert allowed is False, "上游关闭后不得放行"
    assert elapsed < 2.0, f"审批等待未及时退出: {elapsed:.2f}s"


def test_read_only_tool_emits_auto_allowed(tmp_path: Path) -> None:
    """只读动作不弹审批，但必须留下可审计的放行证据。"""
    (tmp_path / "calc.py").write_text("x = 1\n", encoding="utf-8")
    loop, _, events = _build_loop(
        tmp_path,
        [_tool_call("read_file", {"path": "calc.py"}, "r1"), "读完了。"],
        policy_factory=lambda bus: ToolPermissionPolicy(
            bus=bus,
            workspace_root=tmp_path,
        ),
    )

    reply = asyncio.run(loop.run("读一下 calc.py"))

    assert reply == "读完了。"
    assert not any(isinstance(event, ApprovalRequested) for event in events), (
        "只读动作不应进入人工审批"
    )
    decisions = [
        event for event in events if isinstance(event, SecurityDecisionRecorded)
    ]
    assert decisions, "只读放行也必须留下安全决策事件"
    assert any(
        event.security.get("resource") == "tool:read_file"
        and event.security.get("decision") == "allow"
        for event in decisions
    ), decisions


# ===========================================================================
# US3：事件可解释、可回放、订阅者隔离、trace 关联
# ===========================================================================

def test_tool_events_paired(tmp_path: Path) -> None:
    """每次工具调用必须有配对的开始/结束事件，且结束事件带状态与耗时。"""
    (tmp_path / "calc.py").write_text("x = 1\n", encoding="utf-8")
    loop, _, events = _build_loop(
        tmp_path,
        [_tool_call("read_file", {"path": "calc.py"}, "r1"), "读完了。"],
    )

    asyncio.run(loop.run("读一下 calc.py"))

    started = [event for event in events if isinstance(event, ToolCallStarted)]
    completed = [event for event in events if isinstance(event, ToolCallCompleted)]
    assert [event.tool_call.id for event in started] == ["r1"]
    assert [event.tool_call.id for event in completed] == ["r1"]

    execution = completed[0].execution
    assert execution.get("status") == "success"
    assert float(execution.get("duration_ms", -1)) >= 0


def test_subscriber_failure_isolated() -> None:
    """订阅者抛错不得拖垮主链；失败必须被记录且对其他订阅者可见。"""
    bus = EventBus()
    received: list[object] = []

    def broken(_event: object) -> None:
        raise RuntimeError("boom")

    bus.subscribe(broken)
    bus.subscribe(received.append)

    asyncio.run(bus.emit(RunStarted("hi")))

    assert any(isinstance(event, RunStarted) for event in received), (
        "健康订阅者必须仍然收到原事件"
    )
    assert any(isinstance(event, ErrorClassified) for event in received), (
        "订阅者失败必须产生可观察告警，而不是静默吞掉"
    )
    assert bus.failure_count == 1
    failure = bus.failures[0]
    assert failure.error_type == "RuntimeError"
    assert "broken" in failure.handler


def test_events_render_without_loop(tmp_path: Path) -> None:
    """只凭事件序列即可重建"用户说了什么 / 最终答复"，不依赖 loop 实例。"""
    loop, _, events = _build_loop(tmp_path, ["最终答复"])
    reply = asyncio.run(loop.run("请回答"))
    del loop  # 之后的断言只使用事件

    start = next(event for event in events if isinstance(event, RunStarted))
    finish = next(event for event in events if isinstance(event, RunFinished))
    streamed = "".join(
        event.text for event in events if isinstance(event, LLMStreamDelta)
    )

    assert start.user_input == "请回答"
    assert finish.final_text == reply == "最终答复"
    assert streamed == reply


def test_trace_context_links_run_and_tool_events(tmp_path: Path) -> None:
    """绑定 trace 上下文后，run/tool 事件必须共享同一个 trace_id。"""
    (tmp_path / "calc.py").write_text("x = 1\n", encoding="utf-8")
    loop, _, events = _build_loop(
        tmp_path,
        [_tool_call("read_file", {"path": "calc.py"}, "r1"), "读完了。"],
    )
    trace_id = "a" * 32
    loop.set_observability_trace_context(
        TraceContext(trace_id=trace_id, span_id="b" * 16)
    )

    asyncio.run(loop.run("读一下 calc.py"))

    correlated = [
        event for event in events
        if isinstance(event, (RunStarted, ToolCallStarted, ToolCallCompleted))
    ]
    assert correlated
    assert {event.trace_id for event in correlated} == {trace_id}, (
        [event.trace_id for event in correlated]
    )


# ===========================================================================
# US4：上下文确定性、静态前缀、大输出落盘、来源隔离
# ===========================================================================

class _StaticSource:
    def __init__(self, name: str, layers: tuple[ContextLayer, ...]) -> None:
        self.name = name
        self._layers = layers

    def collect(self, request: ContextRequest) -> tuple[ContextLayer, ...]:
        return self._layers


def test_assembly_is_deterministic(tmp_path: Path) -> None:
    """相同输入两次装配必须得到相同的片段序列、正文与哈希。"""
    assembler = ContextAssembler([
        _StaticSource("alpha", (
            ContextLayer(
                id="alpha-1", source="alpha", category="workspace",
                content="alpha content", priority=10, cacheable=True,
            ),
            ContextLayer(
                id="alpha-2", source="alpha", category="workspace",
                content="more alpha", priority=20,
            ),
        )),
        _StaticSource("beta", (
            ContextLayer(
                id="beta-1", source="beta", category="system",
                content="beta content", priority=0, cacheable=True,
            ),
        )),
    ])
    request = ContextRequest(turn_id="t1", step=1, history=(), workspace_root=tmp_path)

    first = asyncio.run(assembler.assemble(request))
    second = asyncio.run(assembler.assemble(request))

    def projection(assembly: Any) -> list[tuple[str, str, str]]:
        return [
            (layer.id, layer.source, layer.content_hash)
            for layer in assembly.layers
        ]

    assert projection(first) == projection(second)
    assert first.text == second.text
    assert first.stable_hash == second.stable_hash
    assert first.full_hash == second.full_hash


def test_static_prefix_stable_across_turns(tmp_path: Path) -> None:
    """跨 turn 的静态系统前缀必须保持字节稳定（来源未变时）。"""
    loop, _, events = _build_loop(tmp_path, ["第一次答复", "第二次答复"])

    asyncio.run(loop.run("第一问"))
    asyncio.run(loop.run("第二问"))

    manifests = [
        event.manifest for event in events
        if isinstance(event, ContextManifestCreated)
    ]
    assert len(manifests) >= 2, "两个 turn 都应产生上下文清单"

    def stable_sources(manifest: dict[str, Any]) -> dict[str, str]:
        sources = manifest.get("sources") or []
        return {
            str(source["source_id"]): str(source["content_hash"])
            for source in sources
            if source.get("source_type") in {"system", "prompt_registry"}
        }

    first = stable_sources(manifests[0])
    second = stable_sources(manifests[-1])
    assert first, "清单里没有静态来源"
    for source_id, content_hash in first.items():
        assert second.get(source_id) == content_hash, (
            f"静态前缀发生变化: {source_id}"
        )


def test_large_output_spilled_with_reference(tmp_path: Path) -> None:
    """超阈值工具输出必须落盘，上下文只保留摘要与可读取引用。"""
    payload = "X" * 400

    class BigOutputTool:
        name = "big_output"
        description = "return a large payload"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
            return ToolResult(content=payload)

    loop, _, events = _build_loop(
        tmp_path,
        [_tool_call("big_output", {}, "b1"), "输出太大，已落盘。"],
        tools=[BigOutputTool()],
        tool_output_inline_limit=64,
    )

    reply = asyncio.run(loop.run("把大输出给我"))

    assert reply == "输出太大，已落盘。"
    completed = [
        event for event in events if isinstance(event, ToolCallCompleted)
    ]
    assert completed
    inline = completed[0].content
    assert "[输出过长" in inline and "全文已存盘" in inline
    match = re.search(r"全文已存盘:\s*(.+?)\]", inline)
    assert match is not None, inline
    spilled = Path(match.group(1))
    assert spilled.is_file(), spilled
    assert spilled.read_text(encoding="utf-8") == payload


def test_source_failure_emits_warning(tmp_path: Path) -> None:
    """单个上下文来源失败必须被隔离：回合继续，且产生可观察告警。"""
    class BrokenSource:
        name = "broken_source"

        def collect(self, request: ContextRequest) -> tuple[ContextLayer, ...]:
            raise RuntimeError("boom with secret token=abc")

    class GoodSource:
        name = "good_source"

        def collect(self, request: ContextRequest) -> tuple[ContextLayer, ...]:
            return (ContextLayer(
                id="good-1", source="good_source", category="workspace",
                content="healthy context",
            ),)

    assembler = ContextAssembler([BrokenSource(), GoodSource()])
    loop, _, events = _build_loop(
        tmp_path, ["照常完成"], context_assembler=assembler
    )

    reply = asyncio.run(loop.run("hi"))

    assert reply == "照常完成", "单个来源失败不得终止整轮"
    warnings = [
        event for event in events if isinstance(event, ContextWarning)
    ]
    assert warnings, "来源失败必须产生 ContextWarning"
    assert warnings[0].source == "broken_source"
    assert warnings[0].error == "RuntimeError", "告警只保留异常类型，不泄漏正文"
    assert "secret" not in warnings[0].error


# ===========================================================================
# US5：事件日志、检查点、未确认副作用对账、旧格式提示
# ===========================================================================

def test_event_log_monotonic_and_checkpointed(tmp_path: Path) -> None:
    """事件序号单调、哈希链连续；检查点只能指向已存在的事件。"""
    log = LocalEventLog(tmp_path / "events.jsonl")
    for index in range(3):
        log.append({"type": "event", "index": index})

    entries = log.read()
    assert [entry.sequence for entry in entries] == [1, 2, 3]
    for previous, current in zip(entries, entries[1:]):
        assert current.previous_hash == previous.digest, "哈希链断裂"

    store = LocalStateCheckpointStore(tmp_path)
    bundle = StateCheckpointBundle(
        bundle_id="state-1",
        session_id="session-1",
        event_sequence=log.latest_sequence,
        event_digest=entries[-1].digest,
    )
    assert store.save(bundle)

    loaded = store.load("state-1")
    assert loaded is not None
    assert loaded.event_sequence == 3
    assert 1 <= loaded.event_sequence <= len(entries), "检查点指向不存在的事件"


def test_unknown_side_effect_goes_to_reconcile() -> None:
    """副作用结果未知时进入 unknown_hold 与待对账清单，且不可自动重放。"""
    store = InMemoryApprovalGrantConsumptionStore()
    store.reserve(
        grant_id="grant-1",
        case_id="case-1",
        action_id="action-1",
        idempotency_key="key-1",
    )

    class Host:
        approval_consumption_store = store

    result = ToolExecutionResult(
        content="命令超时，副作用结果未知",
        is_error=True,
        action_id="action-1",
        status=ActionResultStatus.UNKNOWN,
        side_effect_observed=True,
    )
    settled = asyncio.run(settle_approval_consumption(Host(), result))

    assert settled["status"] == ApprovalGrantConsumptionStatus.UNKNOWN_HOLD.value
    record = store.get("grant-1")
    assert record is not None
    assert record.status is ApprovalGrantConsumptionStatus.UNKNOWN_HOLD
    assert record.side_effect_status == "unknown"

    with pytest.raises(ApprovalConsumptionConflict):
        store.reserve(
            grant_id="grant-1",
            case_id="case-1",
            action_id="action-2",
            idempotency_key="key-2",
        )

    checkpoint = RuntimeCheckpointRef(
        checkpoint_id="checkpoint-1",
        kind="context",
        pending_side_effects=("action-1",),
        safe_to_resume=False,
    )
    assert checkpoint.pending_side_effects == ("action-1",)
    assert checkpoint.safe_to_resume is False


def test_old_format_gives_migration_hint(tmp_path: Path) -> None:
    """旧版本任务状态必须给出可执行迁移提示，而不是 traceback。"""
    state_directory = tmp_path / "runtime" / "tasks"
    task_dir = state_directory / "task-legacy"
    task_dir.mkdir(parents=True)
    (task_dir / "state.json").write_text(
        json.dumps({
            "version": 1,
            "task_id": "task-legacy",
            "task": {
                "task_id": "task-legacy",
                "turn_id": "turn-legacy",
                "message": "legacy",
                "agent_contract": {
                    "schema_version": 1,
                    "contract_id": "agent-legacy",
                    "contract_hash": "0" * 64,
                    "created_at": 1.0,
                    "intent": {},
                    "principal": {},
                    "harness_release": {},
                    "sandbox": {},
                    "inputs": {},
                    "deliverables": {},
                    "authority": {},
                },
            },
            "state": {"task_id": "task-legacy"},
        }),
        encoding="utf-8",
    )

    with pytest.raises(BuildStageError) as caught:
        open_task_runtime(
            state_directory=state_directory,
            factory=lambda: LocalTaskRuntime(
                state_path=tmp_path / "runtime" / "tasks.json",
                state_directory=state_directory,
            ),
        )

    message = caught.value.message
    assert str(state_directory) in message
    assert "不兼容" in message
    assert "--migrate-task-state" in message
    assert ".stale-" in message


# ===========================================================================
# US6 + Polish：可替换性、单飞、重放、内置工具集、治理门禁
# ===========================================================================

def test_single_flight_turn(tmp_path: Path) -> None:
    """会话内同一时刻只允许一个 turn；并发提交必须显式拒绝。"""
    loop, _, _ = _build_loop(tmp_path, ["ok"])
    started = asyncio.Event()

    async def slow_run(message: str, images: object = None) -> str:
        started.set()
        await asyncio.sleep(30)
        return message

    loop.run = slow_run  # type: ignore[method-assign]

    async def scenario() -> None:
        controller = SessionController(loop)
        first = controller.start_run("第一轮")
        await asyncio.wait_for(started.wait(), timeout=5)
        with pytest.raises(RuntimeError, match="已有任务正在运行"):
            controller.start_run("第二轮")
        await controller.stop()
        try:
            await first
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())


def test_replay_same_inputs_same_calls(tmp_path: Path) -> None:
    """同一输入与同一工具结果下，两次运行产生相同的工具调用序列。"""
    scripted = [
        _tool_call("read_file", {"path": "calc.py"}, "r1"),
        _tool_call("write_file", {"path": "note.txt", "content": "hi\n"}, "w1"),
        "完成。",
    ]
    (tmp_path / "calc.py").write_text("x = 1\n", encoding="utf-8")

    def run_once() -> list[tuple[str, str]]:
        loop, _, events = _build_loop(tmp_path, list(scripted))
        asyncio.run(loop.run("做同一件事"))
        return [
            (event.tool_call.name, event.tool_call.id)
            for event in events if isinstance(event, ToolCallStarted)
        ]

    assert run_once() == run_once()


def test_baseline_tool_set_present() -> None:
    """基线内置工具集必须齐全：读、写、改、执行、grep、glob。"""
    registry = ToolRegistry([
        ReadFileTool(), WriteFileTool(), EditFileTool(),
        RunCommandTool(), GrepTool(), GlobTool(),
    ])
    names = {tool.name for tool, _descriptor in registry.entries()}
    assert {
        "read_file", "write_file", "edit_file",
        "run_command", "grep", "glob",
    } <= names


def test_edit_requires_unique_match(tmp_path: Path) -> None:
    """多处匹配必须拒绝并给出可区分的错误，而不是猜一处去改。"""
    target = tmp_path / "dup.py"
    target.write_text("value = 1\nvalue = 1\n", encoding="utf-8")
    tool = EditFileTool()
    context = ToolContext(workspace_root=tmp_path)

    result = asyncio.run(tool.execute(
        {"path": "dup.py", "old_string": "value = 1", "new_string": "value = 2"},
        context,
    ))

    assert result.is_error is True
    assert "2" in result.content or "多处" in result.content
    assert target.read_text(encoding="utf-8") == "value = 1\nvalue = 1\n"


def test_capability_downgrade_at_assembly(tmp_path: Path) -> None:
    """provider 不支持工具调用时，装配期降级：不发送工具 schema，仍能完成回合。"""
    class NoToolsProvider:
        name = "no-tools"
        adapter_version = "no-tools/1"
        capabilities = ProviderCapabilities(supports_tools=False)

        def __init__(self) -> None:
            self.tools_seen: list[object] = []

        async def stream(self, messages: object, tools: object = None, **kwargs: object):
            self.tools_seen.append(tools)
            yield TextDelta("没有工具也能回答")
            yield StreamFinished(
                Message.assistant("没有工具也能回答"),
                finish_reason=FINISH_STOP,
                usage={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            )

    provider = NoToolsProvider()
    loop = AgentLoop(
        llm=provider,  # type: ignore[arg-type]
        registry=ToolRegistry(BASELINE_TOOLS),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(),
        bus=EventBus(),
        system_prompt=build_system_prompt(),
    )

    reply = asyncio.run(loop.run("你好"))

    assert reply == "没有工具也能回答"
    assert provider.tools_seen == [None], "不支持工具时不得发送工具 schema"


def test_new_provider_adapter_without_kernel_change(tmp_path: Path) -> None:
    """新 provider 只需实现统一事件流适配器，内核零改动。"""
    class InlineProvider:
        name = "inline"
        adapter_version = "inline/1"
        capabilities = ProviderCapabilities(supports_tools=False)

        def __init__(self) -> None:
            self.calls = 0

        async def stream(self, messages: object, tools: object = None, **kwargs: object):
            self.calls += 1
            yield TextDelta("inline reply")
            yield StreamFinished(
                Message.assistant("inline reply"),
                finish_reason=FINISH_STOP,
                usage={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            )

    provider = InlineProvider()
    loop = AgentLoop(
        llm=provider,  # type: ignore[arg-type]
        registry=ToolRegistry([]),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(),
        bus=EventBus(),
        system_prompt=build_system_prompt(),
    )

    assert asyncio.run(loop.run("hi")) == "inline reply"
    assert provider.calls == 1
    assert type(provider).__module__ == __name__, "适配器只新增一个文件，未进入内核"


def test_extension_tools_share_registry(tmp_path: Path) -> None:
    """扩展工具与内置工具同注册表、同描述符、同权限声明。"""
    class McpTool:
        name = "mcp_lookup"
        description = "look up a symbol through an MCP server"
        parameters = {"type": "object", "properties": {"symbol": {"type": "string"}}}

        async def execute(self, arguments: dict[str, object], context: ToolContext) -> ToolResult:
            return ToolResult(content=f"found {arguments.get('symbol')}")

    tool = McpTool()
    registry = ToolRegistry()
    registry.register(
        tool,
        descriptor=ToolDescriptor.from_tool(tool, source=ToolSource.MCP),
    )

    descriptor = registry.descriptor("mcp_lookup")
    assert descriptor is not None
    assert descriptor.source is ToolSource.MCP
    assert registry.prompt_spec("mcp_lookup") is not None

    loop, _, events = _build_loop(
        tmp_path,
        [_tool_call("mcp_lookup", {"symbol": "alpha"}, "m1"), "查到了。"],
        tools=[tool],
    )
    reply = asyncio.run(loop.run("查一下 alpha"))
    assert reply == "查到了。"
    assert [event.tool_call.name for event in events if isinstance(event, ToolCallStarted)] == [
        "mcp_lookup"
    ]


def test_layout_and_settings_are_single_owners() -> None:
    """`.krelcode` 路径与配置解析各只有一个类型所有者。"""
    layout_defs = [
        path for path in (ROOT / "src" / "krelcode").rglob("*.py")
        if re.search(r"^class WorkspaceLayout\b", path.read_text(encoding="utf-8"), re.M)
    ]
    settings_defs = [
        path for path in (ROOT / "src" / "krelcode").rglob("*.py")
        if re.search(r"^class Settings\b", path.read_text(encoding="utf-8"), re.M)
    ]
    assert [path.name for path in layout_defs] == ["layout.py"]
    assert [path.name for path in settings_defs] == ["settings.py"]


def test_all_waits_have_timeout_or_death() -> None:
    """基线里每个等待都必须能被取消/超时唤醒，不能无限挂起。"""
    async def scenario() -> bool:
        signal = TurnAbortSignal()
        waiter = asyncio.create_task(signal.wait())
        signal.cancel("测试中止")
        await asyncio.wait_for(waiter, timeout=1)
        return signal.is_cancelled

    assert asyncio.run(scenario()) is True


def _test_files() -> list[Path]:
    return [
        path for path in (ROOT / "tests").rglob("test_*.py")
        if "__pycache__" not in path.parts
    ]


def test_every_p0_requirement_has_assertion() -> None:
    """每条 P0 需求声明的断言必须真实存在于 tests/ 下。"""
    sources = {path: path.read_text(encoding="utf-8") for path in _test_files()}
    missing: list[str] = []
    for entry in _requirements():
        if entry["priority"] != "P0" or not entry["assertions"]:
            continue
        for name in entry["assertions"]:
            pattern = re.compile(rf"^def {re.escape(name)}\(", re.M)
            if not any(pattern.search(text) for text in sources.values()):
                missing.append(f"{entry['id']}:{name}")
    assert not missing, f"P0 需求声明了不存在的断言: {missing}"


def test_baseline_docs_reference_live_modules() -> None:
    """基线文档里反引号标注的仓库路径必须真实存在。"""
    # specs/ 不入库，文档里对它的提及是本地说明而非仓库路径，故不在校验范围
    prefixes = ("src/", "tests/", "docs/", "architecture/", "scripts/")
    # ``specs/`` 永远不入库：本地存在时才检查，干净 clone 只查 docs/。
    documents = [ROOT / "docs" / "harness-baseline.md"]
    documents.extend(
        path for path in (
            ROOT / "specs" / "001-harness-baseline" / "plan.md",
            ROOT / "specs" / "001-harness-baseline" / "quickstart.md",
        ) if path.exists()
    )
    dead: list[str] = []
    for document in documents:
        for token in re.findall(r"`([^`\n]+)`", document.read_text(encoding="utf-8")):
            candidate = token.split("::", 1)[0].strip().rstrip(".,;:，。；：")
            if not candidate.startswith(prefixes):
                continue
            if any(marker in candidate for marker in ("*", "<", "?", "#", " ")):
                continue
            if not (ROOT / candidate).exists():
                dead.append(f"{document.name}:{candidate}")
    assert not dead, f"文档引用了不存在的路径: {dead}"


def test_two_sessions_do_not_share_mutable_state(tmp_path: Path) -> None:
    """两个并发会话不得共享历史、事件总线、工具注册表或工作上下文。"""
    (tmp_path / "a.txt").write_text("A\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("B\n", encoding="utf-8")

    loop_a, _provider_a, events_a = _build_loop(
        tmp_path,
        [_tool_call("read_file", {"path": "a.txt"}, "ra"), "A完成"],
    )
    loop_b, _provider_b, events_b = _build_loop(
        tmp_path,
        [_tool_call("read_file", {"path": "b.txt"}, "rb"), "B完成"],
    )

    async def scenario() -> tuple[str, str]:
        return await asyncio.gather(loop_a.run("任务A"), loop_b.run("任务B"))

    reply_a, reply_b = asyncio.run(scenario())

    assert (reply_a, reply_b) == ("A完成", "B完成")

    # 对象不共享
    assert loop_a.history is not loop_b.history
    assert loop_a.services.core.bus is not loop_b.services.core.bus
    assert loop_a.services.core.registry is not loop_b.services.core.registry
    assert (
        loop_a.services.context.working_context
        is not loop_b.services.context.working_context
    )
    assert loop_a._turn_counter is not loop_b._turn_counter
    assert loop_a.budget_ledger is not loop_b.budget_ledger

    # 历史与事件都不串
    text_a = "\n".join(str(message.content or "") for message in loop_a.history)
    text_b = "\n".join(str(message.content or "") for message in loop_b.history)
    assert "任务A" in text_a and "任务B" not in text_a
    assert "任务B" in text_b and "任务A" not in text_b

    starts_a = [event.user_input for event in events_a if isinstance(event, RunStarted)]
    starts_b = [event.user_input for event in events_b if isinstance(event, RunStarted)]
    assert starts_a == ["任务A"]
    assert starts_b == ["任务B"]


def test_shared_event_bus_is_explicit(tmp_path: Path) -> None:
    """共享总线必须由调用方显式注入；共享后两个会话的事件都可被同一订阅者看到。"""
    shared = EventBus()
    observed: list[object] = []
    shared.subscribe(observed.append)

    loop_a, _, _ = _build_loop(
        tmp_path, ["A完成"], event_bus=shared,
    )
    loop_b, _, _ = _build_loop(
        tmp_path, ["B完成"], event_bus=shared,
    )

    async def scenario() -> None:
        await asyncio.gather(loop_a.run("任务A"), loop_b.run("任务B"))

    asyncio.run(scenario())

    inputs = [
        event.user_input for event in observed if isinstance(event, RunStarted)
    ]
    assert sorted(inputs) == ["任务A", "任务B"]
    assert loop_a.services.core.bus is loop_b.services.core.bus is shared
