"""三入口快照一致性（Wave A / US4，见 quickstart.md §2）。

守护："同一份快照"不是文档承诺，而是可断言的字段集合与单位约束——
``/status``、daemon ``status()["runtime"]``、``doctor --runtime`` 必须一致。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.capacity import CapacityClass
from krelcode.scheduling.runtime.execution.fair_scheduler import ClassLimits
from krelcode.contracts.runtime_snapshot import (
    REQUIRED_SECTIONS,
    RuntimeSnapshot,
    SnapshotSchemaMismatch,
    SnapshotSource,
    ensure_compatible,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.scheduling.daemon.server import DaemonServer
from krelcode.doctor import check_runtime
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.runtime_snapshot import TaskRuntimeSnapshot, persisted_snapshot
from krelcode.state.session.commands.context import CommandContext
from krelcode.state.session.commands.handlers.runtime_ops import handle_status
from krelcode.state.session.commands.builtin import builtin_command_specs
from krelcode.state.session.commands.registry import CommandRegistry
from krelcode.state.session.commands.types import CommandKind
from krelcode.state.session.controller import SessionController
from krelcode.state.session.commands.types import CommandRequest


class _IdleExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        await asyncio.sleep(30)
        return task.message


def _task(turn_id: str) -> RuntimeTask:
    return RuntimeTask(
        turn_id=turn_id,
        message="inspect",
        application=ApplicationRequestFactory.from_input_source(
            "headless", goal="inspect"),
    )


class _Loop:
    """`/status` 只用 ``ctx.runtime_snapshot``，其余字段给它占位。"""

    services = object()


def _context(port: object, arguments: str = "") -> CommandContext:
    return CommandContext(
        request=CommandRequest(name="status", arguments=arguments),
        loop=_Loop(),
        command_registry=CommandRegistry(()),
        workspace_root=Path("."),
        runtime_snapshot=port,
    )


async def _status_payload(port: object, arguments: str = "") -> dict[str, object]:
    result = await handle_status(_context(port, arguments))
    return json.loads(result.output[0])


def _daemon_payload(tmp_path: Path, port: object) -> dict[str, object]:
    server = DaemonServer(tmp_path, runtime_snapshot_port=port, log=lambda _m: None)
    payload = server.status()["runtime"]
    assert isinstance(payload, dict)
    return payload


def test_same_field_set_across_surfaces(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime(state_path=tmp_path / "tasks.json")
        handle = runtime.submit(_task("t1"), _IdleExecutor())
        await asyncio.sleep(0.01)
        try:
            port = TaskRuntimeSnapshot(runtime)
            from_status = await _status_payload(port, "--json")
            from_daemon = _daemon_payload(tmp_path, port)
            persisted = persisted_snapshot(tmp_path / "empty-state").as_dict()

            for name, payload in (
                ("/status", from_status),
                ("daemon", from_daemon),
                ("doctor", persisted),
            ):
                missing = [key for key in REQUIRED_SECTIONS if key not in payload]
                assert not missing, f"{name} 缺必需段: {missing}"

            # 结构相同、来源不同：live 三入口都必须报 live
            assert from_status["source"] == "live"
            assert from_daemon["source"] == "live"
            assert persisted["source"] == "persisted"
        finally:
            await runtime.cancel(handle.task_id)

    asyncio.run(scenario())


def test_status_text_renders_all_sections(tmp_path: Path) -> None:
    async def scenario() -> tuple[str, ...]:
        runtime = LocalTaskRuntime(state_path=tmp_path / "tasks.json")
        result = await handle_status(_context(TaskRuntimeSnapshot(runtime)))
        return result.output

    text = "\n".join(asyncio.run(scenario()))
    for marker in ("source: live", "任务:", "租约:", "公平性:", "子代理:",
                   "事件投递:", "事件流:", "容量:", "待对账:"):
        assert marker in text, f"文本视图缺 {marker}"


def test_status_is_dispatched_by_controller_not_swallowed(tmp_path: Path) -> None:
    """/status 必须是业务命令：UI 命令会被 controller 直接返回 unhandled（静默无输出）。"""
    from krelcode.decision.agent.turn.entry.loop import AgentLoop
    from krelcode.decision.llm.providers.mock import MockProvider
    from krelcode.execution.safety.policy import AllowAllPolicy
    from krelcode.execution.safety.tool_context import ToolContext
    from krelcode.state.session.controller import SessionController
    from krelcode.execution.tools.registry import ToolRegistry

    spec = CommandRegistry(builtin_command_specs()).resolve("status")
    assert spec is not None
    assert spec.kind is CommandKind.COMMAND, (
        f"/status 必须是业务命令，当前 kind={spec.kind}（会被前台静默吞掉）")

    loop = AgentLoop(
        llm=MockProvider(),
        registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    controller = SessionController(loop)
    result = asyncio.run(controller.execute_command("/status"))
    assert result.handled is True
    text = "\n".join(result.output)
    assert text.strip(), "/status 不能返回空输出"
    assert "运行时快照不可用" in text or "source:" in text


def test_status_surfaces_recoverable_tasks() -> None:
    """interrupted 是可恢复任务，不能只藏在 by_status 括号里。"""
    from krelcode.contracts.runtime_snapshot import TaskSection

    snapshot = RuntimeSnapshot(
        source=SnapshotSource.LIVE,
        tasks=TaskSection(by_status={"interrupted": 2, "completed": 5}),
    )
    from krelcode.state.session.commands.handlers.runtime_ops import render_runtime_snapshot

    text = "\n".join(render_runtime_snapshot(snapshot))
    assert "待恢复: 2 个" in text


def test_status_without_port_is_explicit() -> None:
    result = asyncio.run(handle_status(_context(None)))
    assert "运行时快照不可用" in result.output[0]


def test_daemon_without_port_reports_unavailable(tmp_path: Path) -> None:
    server = DaemonServer(tmp_path, log=lambda _m: None)
    raw = server.status()["runtime"]
    assert isinstance(raw, dict)
    payload = raw
    assert payload["source"] == SnapshotSource.UNAVAILABLE.value
    assert payload["unavailable_reason"]
    assert payload["tasks"] is None, "不可用时不得伪造 0"


def test_units_are_stable(tmp_path: Path) -> None:
    async def scenario() -> dict[str, object]:
        runtime = LocalTaskRuntime(state_path=tmp_path / "tasks.json")
        handle = runtime.submit(_task("t2"), _IdleExecutor())
        await asyncio.sleep(0.01)
        try:
            return await _status_payload(TaskRuntimeSnapshot(runtime), "--json")
        finally:
            await runtime.cancel(handle.task_id)

    payload = asyncio.run(scenario())
    tasks = payload["tasks"]
    assert isinstance(tasks, dict)
    assert isinstance(tasks["active"], int) and not isinstance(tasks["active"], bool)
    assert isinstance(tasks["queued"], int)
    assert tasks["oldest_queue_wait_ms"] is None or isinstance(
        tasks["oldest_queue_wait_ms"], int)
    assert isinstance(payload["schema_version"], int)


def test_schema_version_mismatch_is_reported() -> None:
    with pytest.raises(SnapshotSchemaMismatch, match="版本不匹配"):
        ensure_compatible(99)


def test_required_sections_constant_guards_drift() -> None:
    """从常量里删一段，本用例必须变红——这就是防漂移的机制。"""
    payload = RuntimeSnapshot(
        source=SnapshotSource.LIVE,
        tasks=None,
    ).as_dict()
    for key in REQUIRED_SECTIONS:
        assert key in payload or payload.get(key) is None, (
            f"REQUIRED_SECTIONS 与 as_dict 漂移: {key}")


def test_status_shows_effective_ceiling_when_total_disabled() -> None:
    """T025：disabled 时文本不能只说"不设总上限"，要报按类合计。"""
    from krelcode.contracts.orchestration_limit import (
        LimitSource,
        OrchestrationLimitView,
    )
    from krelcode.state.session.commands.handlers.runtime_ops import render_runtime_snapshot

    class _Snapshot:
        def as_dict(self) -> dict[str, object]:
            return {}

        source = SnapshotSource.LIVE
        durable = True
        unavailable_reason = ""
        tasks = None
        leases = None
        fairness = None
        subagents = None
        delivery = None
        stream = None
        capacity = None
        reconcile = None

    class _Port:
        def snapshot(self) -> _Snapshot:
            return _Snapshot()

        def limit_view(self) -> OrchestrationLimitView:
            return OrchestrationLimitView(
                total=None, source=LimitSource.DISABLED,
                active_tasks=1, active_subagents=2, queued=0,
                effective_total=10,
            )

    from krelcode.state.session.commands.handlers.runtime_ops import _ACTIVE_PORT
    token = _ACTIVE_PORT.set(_Port())
    try:
        text = "\n".join(render_runtime_snapshot(_Snapshot()))  # type: ignore[arg-type]
    finally:
        _ACTIVE_PORT.reset(token)
    assert "按类合计 10" in text


def test_doctor_runtime_flag_reads_persisted_view(tmp_path: Path) -> None:
    state_dir = tmp_path / ".krelcode" / "runtime" / "tasks"
    task_dir = state_dir / "task-9"
    task_dir.mkdir(parents=True)
    (task_dir / "state.json").write_text(json.dumps({
        "task_id": "task-9",
        "status": "cancelling",
        "updated_at": 1.0,
        "error_info": {"details": {
            "pending_reconcile": True, "residual_state": "task_reap"}},
    }), encoding="utf-8")

    result = check_runtime(tmp_path)
    assert "source=persisted" in result.detail
    assert "待对账 1" in result.detail
    assert "task-9" in result.detail


def test_limit_view_matches_admission_across_configs(tmp_path: Path) -> None:
    """SC-004：总上限 / 任务占用 / 子代理占用 与准入结果一致（三种配置）。"""

    async def scenario() -> list[tuple[int | None, int, int]]:
        rows: list[tuple[int | None, int, int]] = []
        for total, expected_active in ((None, 2), (1, 1), (8, 2)):
            runtime = LocalTaskRuntime(
                max_concurrency=2,
                class_limits=ClassLimits(
                    per_class={
                        CapacityClass.USER_TASK: 2,
                        CapacityClass.SUBAGENT: 8,
                    },
                    total=total,
                ),
            )
            release = asyncio.Event()

            class _Gate:
                def __init__(self) -> None:
                    self.started = 0

                async def execute(self, task: object) -> str:
                    self.started += 1
                    await release.wait()
                    return "ok"

            gate = _Gate()
            handles = [
                runtime.submit(_task(f"u{i}"), gate)  # type: ignore[arg-type]
                for i in range(3)
            ]
            await asyncio.sleep(0.03)
            view = TaskRuntimeSnapshot(runtime).limit_view()
            running = sum(
                1 for item in handles
                if runtime.inspect(item.task_id).status.value == "running")
            rows.append((view.total, running, gate.started))
            release.set()
            for item in handles:
                await asyncio.gather(item.wait(), return_exceptions=True)
            assert view.active_tasks == running, "快照与运行中任务数必须一致"
            assert running == expected_active, (
                f"total={total} 时活动数应为 {expected_active}，实际 {running}")
        return rows

    asyncio.run(scenario())


def test_doctor_reports_no_state_without_faking_numbers(tmp_path: Path) -> None:
    result = check_runtime(tmp_path)
    assert "无持久化任务状态" in result.detail
    assert result.detail.endswith("（source=persisted）")
