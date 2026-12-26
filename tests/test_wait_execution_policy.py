"""Wait strategy, timeout executor, wake inbox and resume probe tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.environment import (
    EnvironmentCapabilities,
    EnvironmentContract,
    EnvironmentInstance,
    EnvironmentKind,
)
from krelcode.contracts.environment_runtime import EnvironmentLease
from krelcode.contracts.waiting import (
    WaitExecutionDecision,
    WaitExecutionPolicy,
    WaitExecutionStrategy,
    WaitRecord,
    WaitSuspendResult,
    WaitTimeoutAction,
    WakeEvent,
)
from krelcode.contracts.workspace_lifecycle import WorkspaceContinuation
from krelcode.decision.agent.turn.tool.wait_executor import WaitRecordExecutor
from krelcode.decision.agent.turn.tool.wait_resume import WaitResumeVerifier
from krelcode.decision.agent.turn.tool.waiting_policy import decide_wait_execution
from krelcode.decision.agent.turn.tool.wait_projection import record_wait_record
from krelcode.state.storage.project_workspace_store import LocalProjectWorkspaceStore
from krelcode.state.storage.wait_store import LocalWaitRecordStore
from krelcode.state.storage.wake_store import LocalWakeInbox
from krelcode.state.storage.workspace_retention import WorkspaceRetentionPolicy, WorkspaceRetentionReaper


def _capabilities(**overrides: object) -> EnvironmentCapabilities:
    values: dict[str, object] = {
        "backend": "test",
        "kind": EnvironmentKind.ISOLATED_WORKSPACE,
        "isolation": "container",
        "supports_snapshots": True,
        "supports_filesystem_snapshot": True,
        "supports_process_pause": True,
        "supports_service_resume": True,
        "supports_port_resume": True,
        "supports_credential_rebind": True,
        "supports_secret_broker": True,
    }
    values.update(overrides)
    return EnvironmentCapabilities(**values)


def test_wait_strategy_uses_duration_capability_and_risk() -> None:
    policy = WaitExecutionPolicy()

    short = decide_wait_execution(
        policy,
        wait_kind="approval",
        deadline_at=10,
        now=0,
        capabilities=_capabilities(),
    )
    shallow = decide_wait_execution(
        policy,
        wait_kind="external_event",
        deadline_at=300,
        now=0,
        capabilities=_capabilities(),
    )
    deep = decide_wait_execution(
        policy,
        wait_kind="approval",
        deadline_at=3600,
        now=0,
        capabilities=_capabilities(supports_process_pause=False),
    )
    no_recovery = decide_wait_execution(
        policy,
        wait_kind="approval",
        deadline_at=3600,
        now=0,
        capabilities=_capabilities(
            supports_snapshots=False,
            supports_filesystem_snapshot=False,
        ),
    )
    blocked = decide_wait_execution(
        policy,
        wait_kind="approval",
        deadline_at=3600,
        now=0,
        capabilities=_capabilities(),
        blocking_resources=("job:active",),
    )
    uncertain = decide_wait_execution(
        policy,
        wait_kind="approval",
        deadline_at=3600,
        now=0,
        capabilities=_capabilities(),
        unconfirmed_side_effects=("effect-1",),
    )

    assert short.strategy is WaitExecutionStrategy.RUNNING
    assert shallow.strategy is WaitExecutionStrategy.SHALLOW_SUSPEND
    assert deep.strategy is WaitExecutionStrategy.DEEP_SUSPEND
    assert no_recovery.strategy is WaitExecutionStrategy.RUNNING
    assert blocked.allowed_to_suspend is False
    assert uncertain.allowed_to_suspend is False
    assert deep.keep_cost > deep.suspend_cost


class _Handler:
    def __init__(self) -> None:
        self.resumed: list[str] = []
        self.escalated: list[str] = []
        self.failed: list[str] = []
        self.delivered: list[str] = []

    async def resume_wait(self, record: WaitRecord) -> bool:
        self.resumed.append(record.wait_id)
        return True

    async def escalate_wait(self, record: WaitRecord) -> bool:
        self.escalated.append(record.wait_id)
        return True

    async def fail_wait(self, record: WaitRecord) -> bool:
        self.failed.append(record.wait_id)
        return True

    async def deliver_wake(
        self,
        event: WakeEvent,
        record: WaitRecord,
    ) -> bool:
        self.delivered.append(event.event_id)
        return True


def _record(
    task_id: str,
    action: WaitTimeoutAction,
) -> WaitRecord:
    return WaitRecord(
        wait_id="",
        task_id=task_id,
        session_id=f"session-{task_id}",
        kind="approval",
        deadline_at=10,
        timeout_action=action,
    )


def test_wait_timeout_executor_handles_all_actions(tmp_path: Path) -> None:
    async def scenario() -> tuple[_Handler, tuple[WaitRecord, ...]]:
        store = LocalWaitRecordStore(tmp_path / "waits.json")
        inbox = LocalWakeInbox(tmp_path / "wakes.json")
        handler = _Handler()
        executor = WaitRecordExecutor(store, inbox, handler)
        keep = store.create(_record("keep", WaitTimeoutAction.KEEP_WAITING))
        store.create(_record("resume", WaitTimeoutAction.RESUME))
        store.create(_record("escalate", WaitTimeoutAction.ESCALATE))
        store.create(_record("fail", WaitTimeoutAction.FAIL))
        await executor.run_once(now=20)
        current = store.get(keep.wait_id)
        assert current is not None
        return handler, (
            current,
            store.find_pending(task_id="escalate")[0],
            store.find_pending(task_id="resume")[0]
            if store.find_pending(task_id="resume") else current,
        )

    handler, values = asyncio.run(scenario())

    assert values[0].deadline_at is not None
    assert values[0].deadline_at > 20
    assert values[0].timeout_attempts == 1
    assert handler.resumed
    assert handler.escalated
    assert handler.failed


def test_wake_inbox_delivers_event_and_resolves_wait(tmp_path: Path) -> None:
    async def scenario() -> tuple[_Handler, WakeEvent]:
        store = LocalWaitRecordStore(tmp_path / "waits.json")
        inbox = LocalWakeInbox(tmp_path / "wakes.json")
        handler = _Handler()
        executor = WaitRecordExecutor(store, inbox, handler)
        record = store.create(WaitRecord(
            wait_id="",
            task_id="task-wake",
            resume_token="token-1",
            kind="external_event",
        ))
        event = inbox.enqueue(WakeEvent(
            event_id="",
            task_id="task-wake",
            source="business_event",
            resume_token="token-1",
            event_type="result_ready",
        ))
        await executor.run_once(now=1)
        assert store.get(record.wait_id).status.value == "resolved"  # type: ignore[union-attr]
        return handler, event

    handler, event = asyncio.run(scenario())

    assert event.event_id in handler.delivered


def test_wait_record_uses_final_suspend_snapshot_and_decision(
    tmp_path: Path,
) -> None:
    store = LocalWaitRecordStore(tmp_path / "waits.json")
    decision = WaitExecutionDecision(
        strategy=WaitExecutionStrategy.DEEP_SUSPEND,
        allowed_to_suspend=True,
        reason="long wait",
        expected_wait_seconds=3600,
    )
    result = WaitSuspendResult(
        decision=decision,
        suspended=True,
        snapshot_id="snap-final",
        snapshot_digest="digest-final",
        evidence={
            "snapshot_path": str(tmp_path / "snapshot"),
            "environment_id": "env-1",
        },
    )

    record = record_wait_record(
        store,
        task_id="task-1",
        session_id="session-1",
        wait={
            "kind": "approval",
            "deadline_at": 10,
            "timeout_action": "escalate",
        },
        continuation=None,
        decision=decision,
        suspend_result=result,
    )

    assert record is not None
    assert record.strategy is WaitExecutionStrategy.DEEP_SUSPEND
    assert record.environment_snapshot_id == "snap-final"
    assert record.environment_snapshot_digest == "digest-final"
    assert record.expected_wait_seconds == 3600


def test_resume_probe_requires_snapshot_and_required_probes(
    tmp_path: Path,
) -> None:
    contract = EnvironmentContract(environment_id="resume")
    instance = EnvironmentInstance(
        instance_id="env-1",
        contract_digest=contract.digest,
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        state="ready",
        workspace_root=str(tmp_path),
        backend="test",
        capabilities=_capabilities(),
    )
    lease = EnvironmentLease(
        lease_id="lease-1",
        task_id="task-1",
        session_id="session-1",
        contract=contract,
        instance=instance,
    )
    record = WaitRecord(
        wait_id="",
        task_id="task-1",
        session_id="session-1",
        environment_snapshot_id="snap-1",
        environment_evidence={"snapshot_path": str(tmp_path / "missing")},
        metadata={
            "required_resume_probes": ["dependency_layer"],
        },
    )
    verifier = WaitResumeVerifier()
    result = asyncio.run(verifier.verify(
        record,
        lease,
        WorkspaceContinuation(workspace_id="workspace-1"),
    ))

    assert result.allowed is False
    assert any(
        item.name == "snapshot.readable" and not item.passed
        for item in result.checks
    )
    assert any(
        item.name == "dependency_layer" and not item.passed
        for item in result.checks
    )


def test_workspace_retention_cleans_wait_and_environment_state(
    tmp_path: Path,
) -> None:
    class Pool:
        def __init__(self) -> None:
            self.disposed: list[str] = []
            self.purged: list[str] = []

        async def dispose_workspace(self, workspace_id: str) -> tuple[str, ...]:
            self.disposed.append(workspace_id)
            return ("env-1",)

        async def purge_environment_snapshots(
            self,
            environment_id: str,
        ) -> tuple[str, ...]:
            self.purged.append(environment_id)
            return ("snap-1",)

    async def scenario() -> tuple[Pool, tuple[str, ...]]:
        store = LocalProjectWorkspaceStore(tmp_path / "workspaces.json")
        workspace = store.get_or_create(
            "workspace-1",
            session_id="session-1",
            retention="task",
        )
        store.record_completion(
            workspace.workspace_id,
            environment_id="env-1",
            snapshot={
                "snapshot_id": "snap-1",
                "contract_digest": "contract",
                "workspace_digest": "digest",
                "path": str(tmp_path / "snapshot"),
            },
        )
        wait_store = LocalWaitRecordStore(tmp_path / "waits.json")
        wait_store.create(WaitRecord(
            wait_id="",
            task_id="task-1",
            session_id="session-1",
        ))
        pool = Pool()
        reaper = WorkspaceRetentionReaper(
            store,
            policy=WorkspaceRetentionPolicy(task_ttl_seconds=1),
            wait_store=wait_store,
            environment_pool=pool,
        )
        archived = await reaper.reap_async(now=workspace.updated_at + 2)
        assert archived == ("workspace-1",)
        assert not wait_store.find_pending(session_id="session-1")
        return pool, archived

    pool, archived = asyncio.run(scenario())

    assert archived == ("workspace-1",)
    assert pool.disposed == ["workspace-1"]
    assert pool.purged == ["env-1"]
