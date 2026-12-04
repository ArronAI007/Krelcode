"""Communication negotiation, backpressure receipts and gap boundaries."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.communication import (
    CommunicationBackpressureMode,
    CommunicationContract,
    CommunicationCursorMode,
    CommunicationDelivery,
    CommunicationGapStatus,
    CommunicationOrderScope,
    CommunicationSemantics,
    TransportBackpressure,
    TransportDisposition,
)
from krelcode.contracts.communication_derivation import negotiate_communication_contract
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.remote_task import RemoteTaskEvent, RemoteTaskEventPage
from krelcode.contracts.remote_wire import RemoteTaskAdmission, RemoteTaskEventKind
from krelcode.contracts.remote_agent import RemoteTaskBinding, RemoteTaskSubmissionReceipt
from krelcode.contracts.team import (
    TeamManifest,
    TeamMember,
    TeamMessage,
    TeamMessageDeliveryStatus,
    TeamMessageKind,
    TeamMessageTransportReceipt,
    TeamState,
)
from krelcode.runtime.execution import LocalTaskRuntime
from krelcode.runtime.orchestration.team.team_coordinator import (
    TeamCoordinator,
    TemplateTeamSubmissionFactory,
)
from krelcode.storage.team_store import LocalTeamStore


class _ImmediateExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return task.task_id


class _ReceiptTransport:
    async def send(
        self,
        message: TeamMessage,
    ) -> TeamMessageTransportReceipt:
        if message.message_id == "throttled":
            return TeamMessageTransportReceipt(
                receipt_id="receipt-throttled",
                disposition=TransportDisposition.THROTTLED,
                backpressure=TransportBackpressure(
                    mode=CommunicationBackpressureMode.RETRY_AFTER,
                    reason_code="tenant_queue_full",
                    retry_after_seconds=12.0,
                    queue_depth_known=True,
                    queue_depth=8,
                    capacity_known=True,
                    max_inflight=8,
                ),
            )
        return TeamMessageTransportReceipt(
            receipt_id="receipt-rejected",
            disposition=TransportDisposition.REJECTED,
            backpressure=TransportBackpressure(
                mode=CommunicationBackpressureMode.REJECT,
                reason_code="scope_denied",
            ),
        )


def test_communication_contract_negotiation_and_binding_round_trip() -> None:
    remote = CommunicationContract(
        contract_id="remote-task-v2",
        version=2,
        semantics=CommunicationSemantics.REQUEST_STREAM,
        order_scope=CommunicationOrderScope.NONE,
        delivery=CommunicationDelivery.AT_LEAST_ONCE,
        cursor_mode=CommunicationCursorMode.NONE,
        event_retention_seconds=60.0,
        supports_snapshot=False,
        backpressure_mode=CommunicationBackpressureMode.RETRY_AFTER,
        max_inflight=4,
    )
    requested = CommunicationContract(
        contract_id="caller-task-v3",
        version=3,
        semantics=CommunicationSemantics.TASK_HANDLE,
        order_scope=CommunicationOrderScope.TASK,
        delivery=CommunicationDelivery.AT_LEAST_ONCE,
        cursor_mode=CommunicationCursorMode.TASK_SEQUENCE,
        event_retention_seconds=300.0,
        supports_snapshot=True,
        backpressure_mode=CommunicationBackpressureMode.RETRY_AFTER,
        max_inflight=8,
    )
    negotiation = negotiate_communication_contract(
        remote,
        requested,
        selected_update_mode="streaming",
    )
    assert not negotiation.compatible
    assert negotiation.effective_contract.semantics is (
        CommunicationSemantics.REQUEST_STREAM)
    assert negotiation.effective_contract.order_scope is (
        CommunicationOrderScope.NONE)
    assert negotiation.effective_contract.cursor_mode is (
        CommunicationCursorMode.NONE)
    assert negotiation.effective_contract.event_retention_seconds == 60.0
    assert negotiation.effective_contract.max_inflight == 4
    assert set(negotiation.reasons) == {
        "semantics_downgraded",
        "order_scope_downgraded",
        "cursor_unavailable",
        "snapshot_unavailable",
    }
    admission = RemoteTaskAdmission(
        accepted=True,
        reason_code="accepted",
    )
    binding = RemoteTaskBinding(
        local_task_id="task-local",
        remote_task_id="task-remote",
        agent_id="agent-a",
        communication_contract=negotiation.effective_contract,
        communication_negotiation=negotiation,
        admission=admission,
    )
    restored = RemoteTaskBinding.from_mapping(binding.to_dict())
    assert restored.communication_contract == (
        negotiation.effective_contract)
    assert restored.communication_negotiation is not None
    assert restored.communication_negotiation.reasons == (
        negotiation.reasons)
    assert restored.admission == admission
    receipt = RemoteTaskSubmissionReceipt(
        accepted=True,
        admission=admission,
        binding=restored,
    )
    assert receipt.to_dict()["binding"]["communication_negotiation"][
        "selected_update_mode"] == "streaming"
    restored_receipt = RemoteTaskSubmissionReceipt.from_dict(
        receipt.to_dict())
    assert restored_receipt.accepted
    assert restored_receipt.binding is not None
    assert restored_receipt.binding.communication_negotiation == (
        negotiation)


def test_remote_event_page_marks_retention_gap_and_snapshot() -> None:
    binding = RemoteTaskBinding(
        local_task_id="task-local",
        remote_task_id="task-remote",
        agent_id="agent-a",
        event_cursor=4,
    )
    page = RemoteTaskEventPage(
        binding=binding,
        events=(RemoteTaskEvent(
            remote_task_id="task-remote",
            sequence=12,
            kind=RemoteTaskEventKind.PROGRESS,
        ),),
        latest_sequence=12,
        requested_after_sequence=4,
        retained_from_sequence=10,
        has_more=False,
    )
    assert page.gap_status is (
        CommunicationGapStatus.HISTORY_UNAVAILABLE)
    assert page.snapshot_required
    payload = page.to_dict()
    assert payload["gap_status"] == "history_unavailable"
    assert payload["snapshot_required"] is True

    contiguous = RemoteTaskEventPage(
        binding=binding,
        events=(RemoteTaskEvent(
            remote_task_id="task-remote",
            sequence=5,
            kind=RemoteTaskEventKind.PROGRESS,
        ),),
        requested_after_sequence=4,
        retained_from_sequence=5,
    )
    assert contiguous.gap_status is CommunicationGapStatus.NONE
    assert not contiguous.snapshot_required


def test_team_transport_persists_throttle_and_rejection_receipts(
    tmp_path: Path,
) -> None:
    manifest = TeamManifest(
        team_id="team-communication",
        objective="deliver durable messages",
        owner_member_id="lead",
        members=(TeamMember(
            agent_id="lead",
            role="coordinator",
        ),),
    )
    messages = tuple(
        TeamMessage(
            message_id=message_id,
            team_id=manifest.team_id,
            sender_member_id="lead",
            recipient_member_id="lead",
            kind=TeamMessageKind.STATUS,
            deduplication_key=f"message:{message_id}",
        )
        for message_id in ("throttled", "rejected")
    )
    store = LocalTeamStore(tmp_path / "teams.json")
    store.put(TeamState(manifest=manifest, messages=messages))
    coordinator = TeamCoordinator(
        store,
        LocalTaskRuntime(),
        TemplateTeamSubmissionFactory(
            RuntimeTask(
                task_id="template",
                turn_id="template",
                message="template",
                application=ApplicationRequestFactory.from_input_source(
                    "headless", goal="template"),
            ),
            lambda member: _ImmediateExecutor(),
        ),
    )
    delivered = asyncio.run(coordinator.deliver_pending(
        manifest.team_id,
        _ReceiptTransport(),
        now=100.0,
        backoff_seconds=3.0,
    ))
    assert delivered == ()
    state = coordinator.state(manifest.team_id)
    throttled = next(
        item for item in state.messages if item.message_id == "throttled")
    rejected = next(
        item for item in state.messages if item.message_id == "rejected")
    assert throttled.delivery_status is (
        TeamMessageDeliveryStatus.RETRY_WAIT)
    assert throttled.retry_at == 112.0
    assert throttled.transport_receipt is not None
    assert throttled.transport_receipt.backpressure.queue_depth == 8
    assert rejected.delivery_status is (
        TeamMessageDeliveryStatus.DEAD_LETTER)
    assert rejected.transport_receipt is not None
    assert rejected.transport_receipt.disposition is (
        TransportDisposition.REJECTED)
    restored = LocalTeamStore(
        tmp_path / "teams.json").get(manifest.team_id)
    assert restored is not None
    restored_receipt = next(
        item.transport_receipt for item in restored.messages
        if item.message_id == "throttled")
    assert restored_receipt is not None
    assert restored_receipt.backpressure.reason_code == (
        "tenant_queue_full")
