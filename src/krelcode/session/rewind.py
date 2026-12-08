"""对话级 rewind：turn 时间线、联合恢复与历史点分叉。

该模块不依赖终端或命令注册表。它以 EventBus 旁路订阅者身份记录每轮边界：
- history_before/history_after：只复制会话事实，不触碰执行内核；
- plan_before/plan_after：计划快照、审批状态与权限模式联合保存；
- checkpoint turn_id：由 CheckpointManager 按同一稳定 turn id 分组。

``RewindCoordinator`` 先完整校验并恢复文件检查点，再切换 history/plan。
失败时文件层自行回滚且会话保持不变；成功后 recorder 追加权威 history 快照。
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from ..agent.context.context_plan import ContextPlanSnapshot
from ..agent.context.context_checkpoint import ContextCheckpointStore
from ..agent.turn.entry.loop import AgentLoop
from ..agent.turn.entry.runtime import AgentRuntime
from ..core.events import EventBus, PlanUpdated, RunCancelled, RunFinished, RunStarted
from krelcode.core.events import AgentEvent
from ..core.messages import Message
from krelcode.contracts.plan import PlanApprovalStatus, PlanControlMode
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.plan_ops import legacy_plan_control
from ..safety.runtime import (
    PlanApprovalCoordinator,
    PlanCheckpoint,
    PlanSnapshot,
)
from ..contracts.tool import PermissionMode
from .branch_summary import abandoned_suffix, summarize_branch
from .checkpoint import (
    CheckpointRestoreError,
    RestoreTurnsResult,
)
from .compact_checkpoint import restore_compact_checkpoint
from .compact_checkpoint import CompactCheckpointStore
from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from .continuation import SessionContinuationAdapter
from .lifecycle import SessionLifecycle
from .runtime_ports import CheckpointPort, RestoreTurnsResultPort


class RewindError(RuntimeError):
    """无法安全执行 rewind/fork。"""


@dataclass
class TurnEntry:
    turn_id: str
    session_id: str
    index: int
    label: str
    started_at: float
    history_before: Tuple[Message, ...]
    plan_before: PlanCheckpoint
    ended_at: Optional[float] = None
    history_after: Optional[Tuple[Message, ...]] = None
    plan_after: Optional[PlanCheckpoint] = None
    checkpoint_ids: Tuple[int, ...] = field(default_factory=tuple)
    context_checkpoint_before: str = ""
    context_checkpoint_after: str = ""
    cancelled: bool = False

    @property
    def complete(self) -> bool:
        return self.ended_at is not None and self.history_after is not None

    @property
    def status(self) -> str:
        if not self.complete:
            return "running"
        return "cancelled" if self.cancelled else "done"


class TurnTimeline:
    """当前进程会话的 turn 边界索引。"""

    def __init__(
        self,
        bus: EventBus,
        get_history: Callable[[], List[Message]],
        plan_manager: PlanApprovalCoordinator,
        checkpoints: Optional[CheckpointPort] = None,
        context_checkpoints: Optional[ContextCheckpointStore] = None,
    ) -> None:
        self.bus = bus
        self._get_history = get_history
        self.plan_manager = plan_manager
        self.checkpoints = checkpoints
        self.context_checkpoints = context_checkpoints
        self.entries: List[TurnEntry] = []
        self._active: Optional[TurnEntry] = None
        self._unsubscribe: Optional[Callable[[], None]] = None

    def attach(self) -> None:
        if self._unsubscribe is None:
            self._unsubscribe = self.bus.subscribe(self.on_event)

    def detach(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    def clear(self) -> None:
        self.entries.clear()
        self._active = None

    def on_event(self, event: AgentEvent) -> None:
        if isinstance(event, RunStarted):
            self._start(event)
        elif isinstance(event, PlanUpdated):
            self._record_plan(event)
        elif isinstance(event, RunFinished):
            self._finish(event.turn_id, cancelled=False)
        elif isinstance(event, RunCancelled):
            self._finish(event.turn_id, cancelled=True)

    def _start(self, event: RunStarted) -> None:
        if self._active is not None:
            # 防御异常订阅时序：没有终态的旧轮不应阻塞后续边界索引。
            self._active.ended_at = time.time()
            self._active.history_after = self._snapshot_history()
            self._active.plan_after = self.plan_manager.checkpoint()
            self._active.cancelled = True
        history = self._snapshot_history()
        before = history[:-1] if history else ()
        plan = self.plan_manager.checkpoint()
        context_checkpoint = None
        if self.context_checkpoints is not None:
            context_checkpoint = self.context_checkpoints.latest_before(
                event.session_id, time.time())
        entry = TurnEntry(
            turn_id=event.turn_id or f"turn-{len(self.entries) + 1}",
            session_id=event.session_id,
            index=len(self.entries) + 1,
            label=" ".join(event.user_input.split())[:80] or "(无输入)",
            started_at=time.time(),
            history_before=before,
            plan_before=plan,
            plan_after=plan,
            context_checkpoint_before=(
                context_checkpoint.id if context_checkpoint is not None else ""),
        )
        self.entries.append(entry)
        self._active = entry

    def _record_plan(self, event: PlanUpdated) -> None:
        entry = self._active
        if entry is None:
            return
        if event.turn_id and event.turn_id != entry.turn_id:
            return
        current = self.plan_manager.checkpoint()
        status = current.status
        mode = current.permission_mode
        if mode is PermissionMode.PLAN:
            status = PlanApprovalStatus.PENDING
        elif status is PlanApprovalStatus.PENDING:
            status = PlanApprovalStatus.APPROVED
        if event.plan_control:
            control = PlanControl.from_mapping(event.plan_control)
        else:
            control = legacy_plan_control(
                event.items,
                event.statuses,
                active_index=event.active_index,
                explanation=event.explanation,
                mode=(
                    self.plan_manager.control.mode
                    if self.plan_manager.control.nodes
                    else (
                        PlanControlMode.PLAN_MODE
                        if mode is PermissionMode.PLAN
                        else PlanControlMode.TODO
                    )
                ),
                approval=status,
            )
        entry.plan_after = PlanCheckpoint(
            snapshot=PlanSnapshot(
                items=tuple(event.items),
                statuses=tuple(event.statuses),
                active_index=event.active_index,
                explanation=event.explanation,
            ),
            status=status,
            permission_mode=mode,
            previous_permission_mode=current.previous_permission_mode,
            control=control.with_approval(status),
        )

    def _finish(self, turn_id: str, *, cancelled: bool) -> None:
        entry = self._active
        if entry is None:
            return
        if turn_id and turn_id != entry.turn_id:
            return
        entry.ended_at = time.time()
        entry.history_after = self._snapshot_history()
        if entry.plan_after is None:
            entry.plan_after = entry.plan_before
        entry.cancelled = cancelled
        if self.checkpoints is not None:
            entry.checkpoint_ids = tuple(
                group.seq
                for group in self.checkpoints.groups_for_turn(
                    entry.turn_id, session_id=entry.session_id)
            )
        if self.context_checkpoints is not None:
            context_checkpoint = self.context_checkpoints.latest_for_turn(
                entry.session_id, entry.turn_id)
            entry.context_checkpoint_after = (
                context_checkpoint.id if context_checkpoint is not None else "")
        self._active = None

    def _snapshot_history(self) -> Tuple[Message, ...]:
        return tuple(copy.deepcopy(list(self._get_history())))

    def get(self, index: int) -> TurnEntry:
        if index < 1 or index > len(self.entries):
            raise RewindError(
                f"turn 编号超出范围: {index}（当前 1..{len(self.entries)}）")
        entry = self.entries[index - 1]
        if not entry.complete:
            raise RewindError(f"turn {index} 尚未完成，不能 rewind")
        return entry

    def entries_from(self, index: int) -> Tuple[TurnEntry, ...]:
        self.get(index)
        return tuple(self.entries[index - 1:])

    def truncate_before(self, index: int) -> None:
        """删除第 index 轮及之后的所有内存时间线记录。"""
        if index < 1 or index > len(self.entries) + 1:
            raise RewindError(f"turn 编号超出范围: {index}")
        del self.entries[index - 1:]
        self._active = None

    def render_lines(self) -> List[str]:
        if not self.entries:
            return ["当前没有可回退的 turn"]
        lines = ["可回退 turn（/rewind <n> 回到该轮开始前）:"]
        for entry in self.entries:
            checkpoint = (
                f" · {len(entry.checkpoint_ids)} checkpoint"
                if entry.checkpoint_ids else "")
            lines.append(
                f"  [{entry.index}] {entry.status} · {entry.label}{checkpoint}")
        return lines


@dataclass(frozen=True)
class RewindResult:
    target_index: int
    target_turn_id: str
    label: str
    removed_turns: int
    files: RestoreTurnsResultPort
    context_checkpoint_id: str = ""


@dataclass(frozen=True)
class TurnForkResult:
    source_turn: int
    source_turn_id: str
    label: str
    path: Path
    context_checkpoint_id: str = ""


def _same_messages(
    left: "tuple[Message, ...]",
    right: "tuple[Message, ...]",
) -> bool:
    if len(left) != len(right):
        return False
    return all(
        a.role == b.role and (a.content or "") == (b.content or "")
        for a, b in zip(left, right)
    )


def _project_recorded_history(recorder: object) -> "tuple[Message, ...]":
    """从当前会话文件投影出模型视图（无 entry 时返回空，调用方保留旧行为）。"""
    from .entry_store import load_history_projection

    path = getattr(recorder, "path", None)
    if path is None:
        return ()
    try:
        messages, _stats = load_history_projection(path)
    except OSError:
        return ()
    return tuple(messages)


class RewindCoordinator:
    """把 history、checkpoint 与 plan 的状态切换集中到一个事务边界。"""

    def __init__(
        self,
        *,
        runtime: AgentRuntime,
        loop: AgentLoop,
        session_lifecycle: SessionLifecycle,
        plan_manager: PlanApprovalCoordinator,
        checkpoints: Optional[CheckpointPort] = None,
        compact_checkpoints: Optional[CompactCheckpointStore] = None,
        context_checkpoints: Optional[ContextCheckpointStore] = None,
        context_coordinator: Optional[object] = None,
        timeline: Optional[TurnTimeline] = None,
        continuation: Optional[SessionContinuationAdapter] = None,
    ) -> None:
        self.runtime = runtime
        self.loop = loop
        self.session_lifecycle = session_lifecycle
        self.plan_manager = plan_manager
        self.checkpoints = checkpoints
        self.compact_checkpoints = compact_checkpoints
        self.context_checkpoints = context_checkpoints
        self.context_coordinator = context_coordinator
        self.continuation = continuation or SessionContinuationAdapter(
            loop,
            context_checkpoints=context_checkpoints,
            compact_checkpoints=compact_checkpoints,
            memory_store=loop.services.session.memory,
            task_runtime=runtime.task_runtime,
        )
        self.timeline = timeline or TurnTimeline(
            loop.bus, lambda: self.loop.history, plan_manager, checkpoints,
            context_checkpoints)
        self.timeline.attach()
        # resume/fork 切换会话后，旧会话的 turn 边界不再有效。
        self.session_lifecycle.on_switch = self.timeline.clear

    def _ensure_idle(self) -> None:
        if bool(getattr(self.runtime, "is_running", False)):
            raise RewindError("当前有任务运行中；先 /stop 再 rewind")

    def rewind(self, turn_index: int) -> RewindResult:
        """回到第 N 轮开始前，移除 N..last 的 history/文件/plan 状态。"""
        self._ensure_idle()
        entry = self.timeline.get(turn_index)
        removed = self.timeline.entries_from(turn_index)
        abandoned = abandoned_suffix(self.loop.history, entry.history_before)
        try:
            files = (
                self.checkpoints.restore_turns(
                    [item.turn_id for item in removed],
                    session_id=entry.session_id,
                )
                if self.checkpoints is not None
                else RestoreTurnsResult(0, (), (), ())
            )
        except CheckpointRestoreError as exc:
            raise RewindError(f"文件检查点恢复失败；会话未改变: {exc}") from exc

        history_before = entry.history_before
        context_before = None
        if (
            self.context_checkpoints is not None
            and entry.context_checkpoint_before
        ):
            context_before = self.context_checkpoints.load(
                entry.context_checkpoint_before)
            if context_before is not None and context_before.history:
                history_before = context_before.history
        restored_compact = None
        if self.compact_checkpoints is not None:
            restored_compact = self.compact_checkpoints.find_matching_before(
                history_before,
                session_id=entry.session_id,
                created_at=entry.started_at,
            )
            if context_before is not None:
                history_before = context_before.history or history_before
            elif (
                restored_compact is not None
                and restored_compact.pre_compact_history
            ):
                history_before = restored_compact.pre_compact_history
        continuation_result = None
        if context_before is not None:
            continuation_result = self.continuation.resume(
                RuntimeCheckpointRef(
                    checkpoint_id=context_before.id,
                    kind="context",
                    session_id=entry.session_id,
                    turn_id=context_before.turn_id,
                ),
                refresh_skills=False,
            )
        else:
            self.loop.history = self._history_with_current_system(history_before)
            if restored_compact is not None:
                restore_compact_checkpoint(self.loop, restored_compact)
            else:
                self.loop.rebuild_working_context()
                self.loop.pending_context_refresh = True
            current_plan = self.loop.runtime_state.context.last_context_plan
            if current_plan is None:
                current_plan = ContextPlanSnapshot()
            self.loop.last_context_plan = current_plan.restored_for(self.loop.history, '', working_context_sequence=self.loop.working_context_store.snapshot().sequence)
        summary = summarize_branch(
            abandoned,
            from_turn=str(turn_index),
            to_turn=removed[-1].turn_id if removed else "",
        )
        if summary:
            self.loop.add_runtime_context([summary], source="branch_summary")
            recorder = self.loop.services.session.recorder
            if recorder is not None:
                recorder.record_branch_summary(
                    summary,
                    from_turn=str(turn_index),
                    to_turn=removed[-1].turn_id if removed else "",
                )
        self.plan_manager.restore(entry.plan_before)
        self.timeline.truncate_before(turn_index)

        recorder = self.loop.services.session.recorder
        if recorder is not None:
            recorder.record_rewind(
                target_index=turn_index,
                target_turn_id=entry.turn_id,
                removed_turns=len(removed),
                restored=len(files.restored),
                deleted=len(files.deleted),
                keep_messages=len(history_before),
            )
            projected = tuple(
                message for message in _project_recorded_history(recorder)
                if message.role != "system")
            expected = tuple(
                message for message in history_before
                if message.role != "system")
            if projected and _same_messages(projected, expected):
                # 投影与快照逐条一致时才采用：entry 是真相，但 system 提示变化
                # 会产生额外条目（record_new 的 digest 去重只覆盖历史重排场景），
                # 不一致时保留快照，避免把重复消息带进下一轮。
                self.loop.history = list(
                    self._history_with_current_system(projected))
        return RewindResult(
            target_index=turn_index,
            target_turn_id=entry.turn_id,
            label=entry.label,
            removed_turns=len(removed),
            files=files,
            context_checkpoint_id=(
                continuation_result.checkpoint_id
                if continuation_result is not None else ""),
        )

    def fork_turn(self, turn_index: int, title: str = "") -> TurnForkResult:
        """从第 N 轮结束后的 history/plan 建立新会话；不恢复工作区文件。"""
        self._ensure_idle()
        entry = self.timeline.get(turn_index)
        if entry.history_after is None or entry.plan_after is None:
            raise RewindError(f"turn {turn_index} 的历史边界不完整")
        fork_title = title.strip() or (
            f"Fork · turn {turn_index} · {entry.label[:40]}")
        checkpoint = None
        if (
            self.context_checkpoints is not None
            and entry.context_checkpoint_after
        ):
            checkpoint = self.context_checkpoints.load(
                entry.context_checkpoint_after)
        fork_history = (
            checkpoint.history if checkpoint is not None and checkpoint.history
            else entry.history_after)
        abandoned = abandoned_suffix(self.loop.history, fork_history)
        summary = summarize_branch(
            abandoned,
            from_turn=str(turn_index),
            to_turn="当前",
        )
        if summary:
            self.loop.add_runtime_context([summary], source="branch_summary")
        try:
            path = self.session_lifecycle.fork(
                fork_title,
                history=self._history_with_current_system(fork_history),
                context_checkpoint_id=(
                    checkpoint.id if checkpoint is not None else ""),
            )
        except Exception as exc:
            raise RewindError(f"历史分叉失败: {exc}") from exc
        if summary:
            recorder = self.loop.services.session.recorder
            if recorder is not None:
                recorder.record_branch_summary(
                    summary,
                    from_turn=str(turn_index),
                    to_turn="current",
                )
        self.plan_manager.restore(entry.plan_after)
        return TurnForkResult(
            source_turn=turn_index,
            source_turn_id=entry.turn_id,
            label=entry.label,
            path=path,
            context_checkpoint_id=(
                checkpoint.id if checkpoint is not None else ""),
        )

    def _history_with_current_system(
        self,
        history: Tuple[Message, ...],
    ) -> List[Message]:
        """回退对话消息，但保留当前工作区 system prompt/技能索引。"""
        restored = copy.deepcopy(list(history))
        current = self.loop.history
        if not current or current[0].role != "system":
            return restored
        system = copy.deepcopy(current[0])
        if restored and restored[0].role == "system":
            restored[0] = system
        else:
            restored.insert(0, system)
        return restored
