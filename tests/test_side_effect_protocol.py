"""Side-effect submission, checkpoint and reconciliation protocol tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from krelcode.decision.agent.turn.tool.side_effect_runtime import record_side_effect_event
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.external_state import (
    ExternalObjectObservation,
    ExternalObjectRef,
    ExternalObjectState,
)
from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.side_effects import (
    SideEffectCommitPhase,
    SideEffectCommitProtocolError,
    SideEffectIdempotencyCapability,
    SideEffectIdentity,
    SideEffectStatus,
    SideEffectSubmissionCertainty,
    TaskSideEffectRecord,
)
from krelcode.contracts.side_effects_derivation import advance_side_effect_commit_phase, evaluate_side_effect_replay
from krelcode.contracts.tool import (
    SideEffectKind,
    ToolDescriptor,
    ToolSideEffectContract,
)
from krelcode.core.events import ToolCallCompleted, ToolCallStarted
from krelcode.core.messages import ToolCall
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.recovery_control import reconcile_authoritative_side_effects
from krelcode.scheduling.runtime.execution.task_state_control import unsafe_checkpoint_recovery
from krelcode.contracts.task_errors import (
    RuntimeSideEffectRecoveryRequired,
)


def _task(task_id: str = "effect-task") -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        turn_id=f"turn-{task_id}",
        message="side effect protocol",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="side effect protocol",
        ),
    )


class _Executor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return "done"


def _prepared_effect() -> TaskSideEffectRecord:
    return TaskSideEffectRecord(
        effect_id="effect-1",
        task_id="task-1",
        kind="external_state",
        resource="release-1",
        status=SideEffectStatus.PENDING,
        idempotency_key="action-stable",
        idempotency_capability=SideEffectIdempotencyCapability.REQUEST_KEY,
        idempotency_scope="task:task-1",
        capability_verified_at=1.0,
        submission_certainty=SideEffectSubmissionCertainty.NOT_SUBMITTED,
        commit_phase=SideEffectCommitPhase.PREPARED,
    )


def test_idempotency_key_is_derived_from_logical_call_not_time() -> None:
    first = SideEffectIdentity.derive(
        task_id="task-1",
        turn_id="turn-1",
        tool_name="write_release",
        tool_call_id="call-1",
        arguments={"release": "v1", "body": {"z": 2, "a": 1}},
    )
    second = SideEffectIdentity.derive(
        task_id="task-1",
        turn_id="turn-2",
        tool_name="write_release",
        tool_call_id="call-1",
        arguments={"body": {"a": 1, "z": 2}, "release": "v1"},
    )
    assert first == second
    assert first.idempotency_key.startswith("action-")
    first_record = TaskSideEffectRecord(
        effect_id="effect-1",
        task_id="task-1",
        kind="external_state",
        resource="release-1",
    )
    second_record = TaskSideEffectRecord(
        effect_id="effect-2",
        task_id="task-1",
        kind="external_state",
        resource="release-1",
    )
    assert first_record.idempotency_key != second_record.idempotency_key


def test_submission_requires_capability_receipt_and_checkpoint_order() -> None:
    effect = advance_side_effect_commit_phase(
        _prepared_effect(),
        SideEffectCommitPhase.PRE_CHECKPOINT_SAVED,
        checkpoint_id="checkpoint-before",
    )
    with pytest.raises(SideEffectCommitProtocolError):
        advance_side_effect_commit_phase(
            effect,
            SideEffectCommitPhase.POST_CHECKPOINT_SAVED,
            checkpoint_id="checkpoint-after",
        )
    effect = advance_side_effect_commit_phase(
        effect,
        SideEffectCommitPhase.SUBMITTED,
    )
    with pytest.raises(SideEffectCommitProtocolError):
        advance_side_effect_commit_phase(
            effect,
            SideEffectCommitPhase.RECEIPT_RECORDED,
        )
    effect = replace(effect, status=SideEffectStatus.COMMITTED)
    effect = advance_side_effect_commit_phase(
        effect,
        SideEffectCommitPhase.RECEIPT_RECORDED,
        receipt_id="receipt-1",
        receipt_digest="b" * 64,
    )
    assert not evaluate_side_effect_replay((effect,)).allowed
    effect = advance_side_effect_commit_phase(
        effect,
        SideEffectCommitPhase.POST_CHECKPOINT_SAVED,
        checkpoint_id="checkpoint-after",
    )
    effect = advance_side_effect_commit_phase(
        effect,
        SideEffectCommitPhase.STATE_COMMITTED,
    )
    assert evaluate_side_effect_replay((effect,)).allowed


def test_metadata_idempotent_flag_does_not_prove_replay_safety() -> None:
    effect = TaskSideEffectRecord(
        effect_id="effect-metadata",
        task_id="task-1",
        kind="external_state",
        resource="release-1",
        status=SideEffectStatus.COMMITTED,
        idempotency_key="claimed-by-tool",
        metadata={"idempotent": True, "replay_safe": True},
    )
    decision = evaluate_side_effect_replay((effect,))
    assert not decision.allowed
    assert decision.blocking_effect_ids == ("effect-metadata",)


def test_unknown_effect_is_reconciled_before_checkpoint_recovery() -> None:
    class NotAppliedQuery:
        async def query(
            self,
            ref: ExternalObjectRef,
        ) -> ExternalObjectObservation:
            return ExternalObjectObservation(
                ref=ref,
                state=ExternalObjectState.NOT_APPLIED,
                authoritative=True,
                version="8",
            )

    async def scenario() -> None:
        runtime = LocalTaskRuntime(authoritative_query=NotAppliedQuery())
        handle = runtime.submit(_task("reconcile-task"), _Executor())
        await handle.wait()
        runtime.record_side_effect(
            handle.task_id,
            TaskSideEffectRecord(
                effect_id="effect-reconcile",
                task_id=handle.task_id,
                kind="external_state",
                resource="release-1",
                status=SideEffectStatus.UNKNOWN,
                external_object_id="release-1",
                external_system="release-service",
                authoritative_query={"operation": "get_release"},
            ),
        )
        checkpoint = RuntimeCheckpointRef(
            checkpoint_id="checkpoint-unknown",
            kind="runtime",
            task_id=handle.task_id,
            safe_to_resume=False,
            pending_side_effects=("effect-reconcile",),
        )
        state = runtime.record_checkpoint(handle.task_id, checkpoint)
        assert unsafe_checkpoint_recovery(
            handle.task_id,
            state.checkpoint,
            state.continuation,
            state.side_effects,
        ) is not None
        state, checks = await reconcile_authoritative_side_effects(
            runtime,
            handle.task_id,
            state,
        )
        assert checks[0].passed
        assert state.side_effects[0].status is SideEffectStatus.NOT_APPLIED
        assert (
            state.side_effects[0].commit_phase
            is SideEffectCommitPhase.RECONCILED
        )
        assert unsafe_checkpoint_recovery(
            handle.task_id,
            state.checkpoint,
            state.continuation,
            state.side_effects,
        ) is None

    asyncio.run(scenario())


def test_authoritative_receipt_unblocks_verified_idempotent_effect() -> None:
    class AppliedQuery:
        async def query(
            self,
            ref: ExternalObjectRef,
        ) -> ExternalObjectObservation:
            return ExternalObjectObservation(
                ref=ref,
                state=ExternalObjectState.APPLIED,
                authoritative=True,
                version="9",
                evidence={
                    "provider_receipt_id": "provider-receipt-9",
                    "provider_receipt_digest": "c" * 64,
                },
            )

    async def scenario() -> None:
        runtime = LocalTaskRuntime(authoritative_query=AppliedQuery())
        handle = runtime.submit(_task("applied-task"), _Executor())
        await handle.wait()
        runtime.record_side_effect(
            handle.task_id,
            TaskSideEffectRecord(
                effect_id="effect-applied",
                task_id=handle.task_id,
                kind="external_state",
                resource="release-1",
                status=SideEffectStatus.UNKNOWN,
                idempotency_key="action-applied",
                idempotency_capability=(
                    SideEffectIdempotencyCapability.REQUEST_KEY),
                idempotency_scope=f"task:{handle.task_id}",
                capability_verified_at=1.0,
                external_object_id="release-1",
                external_system="release-service",
                authoritative_query={"operation": "get_release"},
            ),
        )
        state = runtime.record_checkpoint(
            handle.task_id,
            RuntimeCheckpointRef(
                checkpoint_id="checkpoint-applied",
                kind="runtime",
                task_id=handle.task_id,
                safe_to_resume=False,
                pending_side_effects=("effect-applied",),
            ),
        )
        state, checks = await reconcile_authoritative_side_effects(
            runtime,
            handle.task_id,
            state,
        )
        effect = state.side_effects[0]
        assert checks[0].passed
        assert effect.status is SideEffectStatus.COMMITTED
        assert effect.commit_phase is SideEffectCommitPhase.RECONCILED
        assert effect.provider_receipt_id == "provider-receipt-9"
        assert evaluate_side_effect_replay((effect,)).allowed
        assert unsafe_checkpoint_recovery(
            handle.task_id,
            state.checkpoint,
            state.continuation,
            state.side_effects,
        ) is None

    asyncio.run(scenario())


def test_side_effect_event_records_pre_post_checkpoints_and_receipt() -> None:
    class Registry:
        def descriptor(self, name: str) -> ToolDescriptor | None:
            if name != "publish":
                return None
            return ToolDescriptor(
                side_effect=ToolSideEffectContract(
                    kind=SideEffectKind.EXTERNAL_STATE,
                    replay_safe=False,
                    idempotent=True,
                    idempotency_capability="request_key",
                    capability_verified_at=1.0,
                ),
            )

    class TaskRuntime:
        def __init__(self) -> None:
            self.state = SimpleNamespace(side_effects=())
            self.checkpoints = 0

        def inspect(self, task_id: str) -> object:
            return self.state

        def record_side_effect(
            self,
            task_id: str,
            effect: TaskSideEffectRecord,
        ) -> None:
            self.state = SimpleNamespace(side_effects=(effect,))

        def update_side_effect(
            self,
            task_id: str,
            effect_id: str,
            status: SideEffectStatus | str,
            **updates: object,
        ) -> None:
            effect = self.state.side_effects[0]
            self.state = SimpleNamespace(side_effects=(replace(
                effect,
                status=SideEffectStatus(status),
                **updates,
            ),))

        def request_checkpoint(
            self,
            task_id: str,
            trigger: object,
            **kwargs: object,
        ) -> RuntimeCheckpointRef:
            self.checkpoints += 1
            return RuntimeCheckpointRef(
                checkpoint_id=f"checkpoint-{self.checkpoints}",
                kind="runtime",
                task_id=task_id,
            )

    async def scenario() -> None:
        task_runtime = TaskRuntime()
        runtime = SimpleNamespace(
            _query=SimpleNamespace(task_id="task-1", turn_id="turn-1"),
            task_runtime=task_runtime,
            bus=SimpleNamespace(),
        )
        loop = SimpleNamespace(
            services=SimpleNamespace(
                core=SimpleNamespace(registry=Registry())))
        call = ToolCall(
            id="call-publish",
            name="publish",
            arguments={"release": "v1"},
        )
        await record_side_effect_event(
            runtime,
            ToolCallStarted(call),
            loop,
        )
        pending = task_runtime.state.side_effects[0]
        assert pending.commit_phase is (
            SideEffectCommitPhase.PRE_CHECKPOINT_SAVED)
        assert pending.pre_effect_checkpoint_id == "checkpoint-1"
        await record_side_effect_event(
            runtime,
            ToolCallCompleted(
                tool_call=call,
                content='{"receipt_id":"provider-1"}',
                is_error=False,
                data={"receipt_id": "provider-1"},
            ),
            loop,
        )
        committed = task_runtime.state.side_effects[0]
        assert committed.status is SideEffectStatus.COMMITTED
        assert committed.commit_phase is SideEffectCommitPhase.STATE_COMMITTED
        assert committed.pre_effect_checkpoint_id == "checkpoint-1"
        assert committed.post_effect_checkpoint_id == "checkpoint-2"
        assert committed.provider_receipt_id == "provider-1"
        assert committed.provider_receipt_digest
        assert evaluate_side_effect_replay((committed,)).allowed

    asyncio.run(scenario())


def test_side_effect_submission_stops_without_pre_effect_checkpoint() -> None:
    class Registry:
        def descriptor(self, name: str) -> ToolDescriptor | None:
            return ToolDescriptor(
                side_effect=ToolSideEffectContract(
                    kind=SideEffectKind.EXTERNAL_STATE,
                ),
            )

    class TaskRuntime:
        def __init__(self) -> None:
            self.state = SimpleNamespace(side_effects=())

        def inspect(self, task_id: str) -> object:
            return self.state

        def record_side_effect(
            self,
            task_id: str,
            effect: TaskSideEffectRecord,
        ) -> None:
            self.state = SimpleNamespace(side_effects=(effect,))

        def update_side_effect(
            self,
            task_id: str,
            effect_id: str,
            status: SideEffectStatus | str,
            **updates: object,
        ) -> None:
            effect = self.state.side_effects[0]
            self.state = SimpleNamespace(side_effects=(replace(
                effect,
                status=SideEffectStatus(status),
                **updates,
            ),))

        def request_checkpoint(
            self,
            task_id: str,
            trigger: object,
            **kwargs: object,
        ) -> None:
            return None

    async def scenario() -> None:
        task_runtime = TaskRuntime()
        runtime = SimpleNamespace(
            _query=SimpleNamespace(task_id="task-1", turn_id="turn-1"),
            task_runtime=task_runtime,
            bus=SimpleNamespace(),
        )
        loop = SimpleNamespace(
            services=SimpleNamespace(
                core=SimpleNamespace(registry=Registry())))
        with pytest.raises(RuntimeSideEffectRecoveryRequired):
            await record_side_effect_event(
                runtime,
                ToolCallStarted(ToolCall(
                    id="call-publish",
                    name="publish",
                    arguments={"release": "v1"},
                )),
                loop,
            )
        effect = task_runtime.state.side_effects[0]
        assert effect.status is SideEffectStatus.NOT_APPLIED
        assert effect.pre_effect_checkpoint_id == ""

    asyncio.run(scenario())


def test_logical_operation_id_stabilizes_effect_identity_across_call_ids() -> None:
    class Registry:
        def descriptor(self, name: str) -> ToolDescriptor | None:
            if name != "job_kill":
                return None
            return ToolDescriptor(
                side_effect=ToolSideEffectContract(
                    kind=SideEffectKind.PROCESS,
                    replay_safe=False,
                    idempotent=False,
                    operation_id_argument="job_id",
                ),
            )

    class TaskRuntime:
        def __init__(self) -> None:
            self.state = SimpleNamespace(side_effects=())
            self.checkpoints = 0

        def inspect(self, task_id: str) -> object:
            return self.state

        def record_side_effect(self, task_id: str, effect: TaskSideEffectRecord) -> None:
            self.state = SimpleNamespace(side_effects=tuple(self.state.side_effects) + (effect,))

        def update_side_effect(
            self,
            task_id: str,
            effect_id: str,
            status: SideEffectStatus | str,
            **updates: object,
        ) -> None:
            effect = next(
                item for item in self.state.side_effects
                if item.effect_id == effect_id)
            updated = replace(effect, status=SideEffectStatus(status), **updates)
            self.state = SimpleNamespace(side_effects=tuple(
                updated if item.effect_id == effect_id else item
                for item in self.state.side_effects))

        def request_checkpoint(self, task_id: str, trigger: object, **kwargs: object) -> RuntimeCheckpointRef:
            self.checkpoints += 1
            return RuntimeCheckpointRef(
                checkpoint_id=f"checkpoint-{self.checkpoints}",
                kind="runtime",
                task_id=task_id,
            )

    async def scenario() -> None:
        task_runtime = TaskRuntime()
        runtime = SimpleNamespace(
            _query=SimpleNamespace(task_id="task-1", turn_id="turn-1"),
            task_runtime=task_runtime,
            bus=SimpleNamespace(),
        )
        loop = SimpleNamespace(
            services=SimpleNamespace(core=SimpleNamespace(registry=Registry())))
        first = ToolCall(id="call-1", name="job_kill", arguments={"job_id": "job_42"})
        retry = ToolCall(id="call-2", name="job_kill", arguments={"job_id": "job_42"})
        await record_side_effect_event(runtime, ToolCallStarted(first), loop)
        original = task_runtime.state.side_effects[0]
        task_runtime.update_side_effect(
            "task-1", original.effect_id, SideEffectStatus.NOT_APPLIED)
        await record_side_effect_event(runtime, ToolCallStarted(retry), loop)
        effects = task_runtime.state.side_effects
        assert len(effects) == 1, "同一逻辑操作（同一 job_id）不应重复登记 effect"
        assert task_runtime.checkpoints == 1
        expected = SideEffectIdentity.derive(
            task_id="task-1",
            turn_id="turn-1",
            tool_name="job_kill",
            tool_call_id="call-1",
            arguments={"job_id": "job_42"},
            logical_operation_id="job_42",
        )
        assert effects[0].idempotency_key == expected.idempotency_key
        assert effects[0].effect_id == expected.effect_id

    asyncio.run(scenario())


def test_builtin_tools_declare_side_effect_contracts() -> None:
    from krelcode.execution.tools.builtin.edit_file import EditFileTool
    from krelcode.execution.tools.builtin.job_tools import JobKillTool
    from krelcode.execution.tools.builtin.write_file import WriteFileTool

    write = ToolDescriptor.from_tool(WriteFileTool()).side_effect
    assert write.kind is SideEffectKind.FILE_MUTATION
    assert write.idempotent is True
    assert write.idempotency_capability == "request_key"
    assert write.operation_id_argument == "path"

    edit = ToolDescriptor.from_tool(EditFileTool()).side_effect
    assert edit.kind is SideEffectKind.FILE_MUTATION
    assert edit.replay_safe is False
    assert edit.idempotent is False
    assert edit.operation_id_argument == "path"

    kill = ToolDescriptor.from_tool(JobKillTool()).side_effect
    assert kill.kind is SideEffectKind.PROCESS
    assert kill.replay_safe is False
    assert kill.operation_id_argument == "job_id"
    assert kill.authoritative_object_type == "shell_job"


def test_declared_scope_label_is_accepted_only_with_proof() -> None:
    def committed(scope: str) -> TaskSideEffectRecord:
        return TaskSideEffectRecord(
            effect_id="effect-scope",
            task_id="task-1",
            kind="external_state",
            resource="release-1",
            status=SideEffectStatus.COMMITTED,
            idempotency_key="action-scope",
            idempotency_capability=SideEffectIdempotencyCapability.REQUEST_KEY,
            idempotency_scope=scope,
            capability_verified_at=1.0,
            submission_certainty=SideEffectSubmissionCertainty.CONFIRMED,
            commit_phase=SideEffectCommitPhase.STATE_COMMITTED,
            pre_effect_checkpoint_id="checkpoint-1",
            post_effect_checkpoint_id="checkpoint-2",
            provider_receipt_id="receipt-1",
            provider_receipt_digest="d" * 64,
        )

    assert evaluate_side_effect_replay(
        (committed("scope:account:42"),)).allowed
    assert not evaluate_side_effect_replay(
        (committed("scope:"),)).allowed
    assert not evaluate_side_effect_replay(
        (committed("unscoped"),)).allowed


def test_explicit_operation_id_argument_overrides_path_and_call_id() -> None:
    from krelcode.execution.tools.builtin.write_file import WriteFileTool

    class Registry:
        def descriptor(self, name: str) -> ToolDescriptor | None:
            if name != "write_file":
                return None
            return ToolDescriptor.from_tool(WriteFileTool())

    class TaskRuntime:
        def __init__(self) -> None:
            self.effects: list[TaskSideEffectRecord] = []
            self.checkpoints = 0

        def inspect(self, task_id: str) -> object:
            return SimpleNamespace(side_effects=tuple(self.effects))

        def record_side_effect(self, task_id: str, effect: TaskSideEffectRecord) -> None:
            self.effects.append(effect)

        def update_side_effect(
            self,
            task_id: str,
            effect_id: str,
            status: SideEffectStatus | str,
            **updates: object,
        ) -> None:
            index = next(i for i, item in enumerate(self.effects)
                         if item.effect_id == effect_id)
            self.effects[index] = replace(
                self.effects[index], status=SideEffectStatus(status), **updates)

        def request_checkpoint(self, task_id: str, trigger: object, **kwargs: object) -> RuntimeCheckpointRef:
            self.checkpoints += 1
            return RuntimeCheckpointRef(
                checkpoint_id=f"checkpoint-{self.checkpoints}",
                kind="runtime",
                task_id=task_id,
            )

    async def scenario() -> None:
        task_runtime = TaskRuntime()
        runtime = SimpleNamespace(
            _query=SimpleNamespace(task_id="task-1", turn_id="turn-1"),
            task_runtime=task_runtime,
            bus=SimpleNamespace(),
        )
        loop = SimpleNamespace(
            services=SimpleNamespace(core=SimpleNamespace(registry=Registry())))
        args = {"path": "src/a.py", "content": "x", "operation_id": "op-release-1"}
        first = ToolCall(id="call-1", name="write_file", arguments=dict(args))
        retry = ToolCall(id="call-2", name="write_file", arguments=dict(args))
        await record_side_effect_event(runtime, ToolCallStarted(first), loop)
        original = task_runtime.effects[0]
        task_runtime.update_side_effect(
            "task-1", original.effect_id, SideEffectStatus.NOT_APPLIED)
        await record_side_effect_event(runtime, ToolCallStarted(retry), loop)
        assert len(task_runtime.effects) == 1
        expected = SideEffectIdentity.derive(
            task_id="task-1",
            turn_id="turn-1",
            tool_name="write_file",
            tool_call_id="call-1",
            arguments=args,
            logical_operation_id="op-release-1",
        )
        assert task_runtime.effects[0].effect_id == expected.effect_id
        assert "operation_id" in WriteFileTool.parameters["properties"]

    asyncio.run(scenario())


def test_reconcile_authoritative_effects_records_runtime_counters() -> None:
    class AppliedQuery:
        async def query(self, ref: ExternalObjectRef) -> ExternalObjectObservation:
            return ExternalObjectObservation(
                ref=ref,
                state=ExternalObjectState.APPLIED,
                authoritative=True,
                version="1",
                evidence={
                    "provider_receipt_id": "receipt-1",
                    "provider_receipt_digest": "e" * 64,
                },
            )

    class FailingQuery:
        async def query(self, ref: ExternalObjectRef) -> ExternalObjectObservation:
            raise RuntimeError("authority down")

    async def scenario() -> None:
        for query, expected_recovered, expected_failures in (
            (AppliedQuery(), 1, 0),
            (FailingQuery(), 0, 1),
        ):
            runtime = LocalTaskRuntime(authoritative_query=query)
            handle = runtime.submit(_task("reconcile-counters"), _Executor())
            await handle.wait()
            runtime.record_side_effect(
                handle.task_id,
                TaskSideEffectRecord(
                    effect_id="effect-counter",
                    task_id=handle.task_id,
                    kind="external_state",
                    resource="release-1",
                    status=SideEffectStatus.UNKNOWN,
                    idempotency_key="action-counter",
                    idempotency_capability=(
                        SideEffectIdempotencyCapability.REQUEST_KEY),
                    idempotency_scope=f"task:{handle.task_id}",
                    capability_verified_at=1.0,
                    external_object_id="release-1",
                    external_system="release-service",
                    authoritative_query={"operation": "get_release"},
                ),
            )
            state = runtime.inspect(handle.task_id)
            await reconcile_authoritative_side_effects(
                runtime, handle.task_id, state)
            assert runtime.side_effect_reconcile_queries == 1
            assert runtime.side_effect_reconcile_recovered == expected_recovered
            assert runtime.side_effect_reconcile_failures == expected_failures

    asyncio.run(scenario())


def test_pending_or_unknown_side_effect_blocks_duplicate_logical_call() -> None:
    from krelcode.execution.tools.builtin.write_file import WriteFileTool

    class Registry:
        def descriptor(self, name: str) -> ToolDescriptor | None:
            if name != "write_file":
                return None
            return ToolDescriptor.from_tool(WriteFileTool())

    class TaskRuntime:
        def __init__(self) -> None:
            self.effects: list[TaskSideEffectRecord] = []
            self.checkpoints = 0

        def inspect(self, task_id: str) -> object:
            return SimpleNamespace(side_effects=tuple(self.effects))

        def record_side_effect(self, task_id: str, effect: TaskSideEffectRecord) -> None:
            self.effects.append(effect)

        def update_side_effect(
            self, task_id: str, effect_id: str,
            status: SideEffectStatus | str, **updates: object,
        ) -> None:
            index = next(
                i for i, item in enumerate(self.effects)
                if item.effect_id == effect_id)
            self.effects[index] = replace(
                self.effects[index], status=SideEffectStatus(status), **updates)

        def request_checkpoint(self, task_id: str, trigger: object, **kwargs: object) -> RuntimeCheckpointRef:
            self.checkpoints += 1
            return RuntimeCheckpointRef(
                checkpoint_id=f"checkpoint-{self.checkpoints}",
                kind="runtime",
                task_id=task_id,
            )

    async def scenario() -> None:
        task_runtime = TaskRuntime()
        runtime = SimpleNamespace(
            _query=SimpleNamespace(task_id="task-1", turn_id="turn-1"),
            task_runtime=task_runtime,
            bus=SimpleNamespace(),
        )
        loop = SimpleNamespace(
            services=SimpleNamespace(core=SimpleNamespace(registry=Registry())))
        args = {"path": "src/a.py", "content": "same"}
        first = ToolCall(id="call-1", name="write_file", arguments=dict(args))
        duplicate = ToolCall(id="call-2", name="write_file", arguments=dict(args))
        await record_side_effect_event(runtime, ToolCallStarted(first), loop)
        with pytest.raises(RuntimeSideEffectRecoveryRequired):
            await record_side_effect_event(
                runtime, ToolCallStarted(duplicate), loop)
        assert len(task_runtime.effects) == 1
        assert task_runtime.effects[0].status is SideEffectStatus.PENDING

    asyncio.run(scenario())


def test_sandbox_denied_tool_is_not_applied_not_unknown_side_effect() -> None:
    from krelcode.execution.tools.builtin.run_command import RunCommandTool
    from krelcode.core.events import SideEffectConfirmationRequired

    class Registry:
        def descriptor(self, name: str) -> ToolDescriptor | None:
            if name != "run_command":
                return None
            return ToolDescriptor.from_tool(RunCommandTool())

    class TaskRuntime:
        def __init__(self) -> None:
            self.effects: list[TaskSideEffectRecord] = []
            self.checkpoints = 0

        def inspect(self, task_id: str) -> object:
            return SimpleNamespace(side_effects=tuple(self.effects))

        def record_side_effect(
            self, task_id: str, effect: TaskSideEffectRecord,
        ) -> None:
            self.effects.append(effect)

        def update_side_effect(
            self, task_id: str, effect_id: str,
            status: SideEffectStatus | str, **updates: object,
        ) -> None:
            index = next(
                i for i, item in enumerate(self.effects)
                if item.effect_id == effect_id)
            self.effects[index] = replace(
                self.effects[index],
                status=SideEffectStatus(status),
                **updates,
            )

        def request_checkpoint(
            self, task_id: str, trigger: object, **kwargs: object,
        ) -> RuntimeCheckpointRef:
            self.checkpoints += 1
            return RuntimeCheckpointRef(
                checkpoint_id=f"checkpoint-{self.checkpoints}",
                kind="runtime",
                task_id=task_id,
            )

    class Bus:
        def __init__(self) -> None:
            self.events: list[object] = []

        async def emit(self, event: object) -> None:
            self.events.append(event)

    async def scenario() -> None:
        for data, diagnostics in (
            ({"sandbox_denied": True}, {}),
            ({}, {"error_kind": "sandbox_denied"}),
        ):
            task_runtime = TaskRuntime()
            bus = Bus()
            runtime = SimpleNamespace(
                _query=SimpleNamespace(task_id="task-1", turn_id="turn-1"),
                task_runtime=task_runtime,
                bus=bus,
            )
            loop = SimpleNamespace(
                services=SimpleNamespace(
                    core=SimpleNamespace(registry=Registry())))
            call = ToolCall(
                id="call-run-command",
                name="run_command",
                arguments={"command": "find . -name '.*'"},
            )
            await record_side_effect_event(
                runtime, ToolCallStarted(call), loop)
            await record_side_effect_event(
                runtime,
                ToolCallCompleted(
                    tool_call=call,
                    content="Sandbox 拒绝命令: 路径越出 Sandbox 允许范围",
                    is_error=True,
                    data=dict(data),
                    diagnostics=dict(diagnostics),
                ),
                loop,
            )
            assert task_runtime.effects[0].status is (
                SideEffectStatus.NOT_APPLIED)
            assert not any(
                isinstance(event, SideEffectConfirmationRequired)
                for event in bus.events
            )

    asyncio.run(scenario())
