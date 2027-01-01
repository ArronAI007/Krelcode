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
import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Tuple

from krelcode.decision.agent.context.context_plan import ContextPlanSnapshot
from krelcode.decision.agent.context.context_checkpoint import ContextCheckpointStore
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.core.events import EventBus, PlanUpdated, RunCancelled, RunFinished, RunStarted
from krelcode.core.events import AgentEvent
from krelcode.core.codec import history_from_dicts, history_to_dicts
from krelcode.core.messages import Message
from krelcode.contracts.plan import PlanApprovalStatus, PlanControlMode
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.plan_ops import legacy_plan_control
from krelcode.execution.safety.runtime import PlanApprovalCoordinator, PlanCheckpoint, PlanSnapshot
from krelcode.contracts.tool import PermissionMode
from .branch_summary import abandoned_suffix, summarize_branch
from .restore import _fold_time_travel, _tt_effect_decision, _tt_select_target
from .session_files import _tt_digest, load_time_travel_records
from .checkpoint import (
    CheckpointRestoreError,
    RestoreTurnsResult,
)
from krelcode.decision.agent.context.context_checkpoint_restore import restore_compact_checkpoint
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
        self.context_checkpoints = context_checkpoints
        self.context_coordinator = context_coordinator
        self.continuation = continuation or SessionContinuationAdapter(
            loop,
            context_checkpoints=context_checkpoints,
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
        if self.context_checkpoints is not None:
            restored_compact = (
                self.context_checkpoints.find_matching_compact_before(
                    history_before,
                    session_id=entry.session_id,
                    created_at=entry.started_at,
                )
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
            projected = _project_recorded_history(recorder)
            if projected:
                # entry 是真相：回退后的历史由"回退点祖先链"投影得到（SC-003）。
                # record_new 现在按当前分支的 digest 序列判重，回退不会重复记录，
                # 因此不再需要"投影与快照一致才采用"的保守分支。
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


def create_time_travel_fork_plan(
    workspace_root: Path,
    *,
    session_id: str = "",
    run_id: str = "",
    sequence: int,
    edit: str = "",
    instruction: str = "",
    write: bool = True,
) -> dict[str, object]:
    import time
    import uuid
    from .session_files import load_time_travel_records, _tt_digest
    records, meta = load_time_travel_records(
        workspace_root, session_id=session_id, run_id=run_id)
    full = _fold_time_travel(records)
    timeline = full["timeline"]
    target = _tt_select_target(records, timeline, sequence)
    if target is None:
        raise ValueError("找不到指定的时间旅行检查点")
    record_index = int(target.get("record_index", 0))
    before = _fold_time_travel(records[:record_index])
    up_to = _fold_time_travel(records[:record_index + 1])
    target_record = dict(records[record_index])
    target_type = str(target.get("type") or "")
    edit_text = str(edit or "").strip()
    instruction_text = str(instruction or "").strip()
    base_history = list(up_to["history"])
    mutation: dict[str, object] = {
        "target_index": target.get("index"),
        "target_sequence": target.get("sequence"),
        "target_type": target_type,
        "type": "checkpoint_only",
        "original": "",
        "replacement": "",
    }
    if edit_text:
        if target_type == "tool_call":
            try:
                parsed = json.loads(edit_text)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                raw_args = target_record.get("arguments")
                mutation.update({
                    "type": "replace_tool_arguments",
                    "original": dict(raw_args) if isinstance(raw_args, Mapping) else {},
                    "replacement": parsed,
                })
                base_history = list(up_to["history"])
                instruction_text = instruction_text or ""
            else:
                mutation.update({
                    "type": "replace_step_input",
                    "original": str(target_record.get("arguments") or ""),
                    "replacement": edit_text,
                })
                base_history = list(before["history"])
        else:
            original = (
                str(target_record.get("user_input") or "")
                or str((before.get("history", []) or [{}])[-1].get("content") or "")
                if isinstance(before.get("history"), list) else "")
            mutation.update({
                "type": "replace_step_input",
                "original": original,
                "replacement": edit_text,
            })
            messages = history_from_dicts(list(before["history"]))
            if messages and messages[-1].role == "user":
                messages[-1] = Message.user(edit_text)
            else:
                messages.append(Message.user(edit_text))
            base_history = history_to_dicts(messages)
            instruction_text = instruction_text or edit_text
    elif instruction_text:
        messages = history_from_dicts(list(up_to["history"]))
        messages.append(Message.user(instruction_text))
        base_history = history_to_dicts(messages)
        mutation.update({
            "type": "resume_with_instruction",
            "replacement": instruction_text,
        })
    replay_plan: list[dict[str, object]] = []
    pending_calls: dict[str, dict[str, object]] = {}
    mutated_call_id = ""
    mutated_args: dict[str, object] | None = None
    if mutation.get("type") == "replace_tool_arguments":
        mutated_call_id = str(target_record.get("tool_call_id") or "")
        replacement = mutation.get("replacement")
        mutated_args = dict(replacement) if isinstance(replacement, Mapping) else None
    for record in records[record_index + 1:]:
        typ = str(record.get("type") or "")
        if typ == "tool_call":
            call_id = str(record.get("tool_call_id") or "")
            pending_calls[call_id] = dict(record)
            continue
        if typ == "llm_response":
            replay_plan.append({
                "sequence": record.get("_sequence"),
                "kind": "model",
                "action": "rerun_model",
                "model": str(record.get("model") or ""),
                "recorded_output_digest": str(record.get("output_digest") or ""),
                "depends_on_mutation": True,
            })
        elif typ == "tool_result":
            call_id = str(record.get("tool_call_id") or "")
            call = pending_calls.pop(call_id, {})
            decision = _tt_effect_decision(record)
            step = {
                "sequence": record.get("_sequence"),
                "kind": "tool",
                "tool_call_id": call_id,
                "tool_name": str(record.get("tool_name") or call.get("tool_name") or ""),
                "action": decision.get("action"),
                "reason": decision.get("reason"),
                "replay_decision": decision,
                "recorded_result_digest": decision.get("result_digest"),
                "depends_on_mutation": True,
            }
            if call_id and call_id == mutated_call_id and mutated_args is not None:
                step["action"] = (
                    "rerun_tool" if decision.get("action") == "replay_recorded"
                    else decision.get("action"))
                step["mutated_arguments"] = mutated_args
                step["arguments_digest"] = _tt_digest(mutated_args)
            replay_plan.append(step)
        elif typ in {"approval_requested", "approval_resolved",
                     "security_decision", "guardrail"}:
            replay_plan.append({
                "sequence": record.get("_sequence"),
                "kind": "hitl" if typ.startswith("approval") else "guardrail",
                "action": "revalidate",
                "type": typ,
                "depends_on_mutation": True,
            })
    requires_confirmation = any(
        item.get("action") in {"reconcile", "manual_review"}
        for item in replay_plan)
    manual_review = any(
        item.get("action") == "manual_review" for item in replay_plan)
    safe_to_autorun = not requires_confirmation
    fork_id = f"fork-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    plan: dict[str, object] = {
        "schema": "time-travel-fork-v1",
        "fork_id": fork_id,
        "created_at": time.time(),
        "session_id": str(meta.get("session_id") or session_id),
        "run_id": run_id,
        "target": {
            "index": target.get("index"),
            "sequence": target.get("sequence"),
            "type": target_type,
            "step": target.get("step"),
            "label": target.get("label"),
        },
        "mutation": mutation,
        "instruction": instruction_text,
        "base_history": base_history,
        "base_history_digest": _tt_digest(base_history),
        "replay_plan": replay_plan,
        "safety": {
            "requires_confirmation": bool(requires_confirmation),
            "manual_review": bool(manual_review),
            "safe_to_autorun": bool(safe_to_autorun),
            "side_effect_actions": [
                {
                    "tool_name": item.get("tool_name"),
                    "action": item.get("action"),
                    "reason": item.get("reason"),
                }
                for item in replay_plan
                if item.get("kind") == "tool"
            ],
            "policy": "recorded facts only; side effects require reconciliation/idempotency",
        },
        "status": "planned",
        "cli_command": (
            f"/timeline fork {target.get('index')} --edit "
            f"{json.dumps(edit_text, ensure_ascii=False)}"
            + (f" --instruction {json.dumps(instruction_text, ensure_ascii=False)}"
               if instruction_text and instruction_text != edit_text else "")
            + " --force"
        ),
    }
    isolated: dict[str, object] = {}
    try:
        from krelcode.core.layout import WorkspaceLayout
        from .lifecycle import WorkspaceSnapshotStore
        layout = WorkspaceLayout.for_workspace(Path(workspace_root))
        store = WorkspaceSnapshotStore(workspace_root)
        snapshot, _previous = store.latest_before(
            str(meta.get("session_id") or session_id),
            float(target.get("timestamp") or 0.0))
        if snapshot is not None:
            workspace_path = layout.time_travel_workspaces / fork_id
            isolated = {
                **store.materialize(str(snapshot.get("snapshot_id") or ""), workspace_path),
                "fully_isolated_execution": False,
                "note": "materialized from workspace checkpoint; run in this directory for isolation",
            }
        else:
            isolated = {"available": False, "reason": "no_workspace_snapshot_before_target"}
    except Exception as exc:
        isolated = {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
    plan["isolated_workspace"] = isolated
    if write:
        from krelcode.core.layout import WorkspaceLayout
        target_dir = WorkspaceLayout.for_workspace(
            Path(workspace_root)).time_travel_forks
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / f"{fork_id}.json"
        path.write_text(
            json.dumps(plan, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        try:
            path.chmod(0o600)
        except OSError:
            pass
        plan["artifact_path"] = str(path)
    return plan
