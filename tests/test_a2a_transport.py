"""A2A Card, task, artifact, streaming and push mapping."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from dataclasses import replace
from pathlib import Path
from typing import AsyncIterator, Mapping

import pytest

from krelcode.contracts.a2a import (
    A2AAgentCard,
    A2AArtifact,
    A2AProtocolMessage,
    A2AProtocolTask,
    A2APushEnvelope,
)
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.communication import (
    CommunicationBackpressureMode,
    CommunicationContract,
    CommunicationCursorMode,
    CommunicationOrderScope,
    CommunicationSemantics,
    TransportBackpressure,
)
from krelcode.contracts.delegation import DelegationContract
from krelcode.contracts.remote_task import RemotePushRegistration, RemoteTaskUpdateMode
from krelcode.contracts.remote_wire import RemoteTaskAdmission, RemoteTaskBackpressureError, RemoteTaskEventKind, RemoteTaskStatus
from krelcode.contracts.remote_agent import RemoteTaskRequest
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.scheduling.gateway.a2a import A2APushVerifier, A2ARemoteAgentTransport
from krelcode.scheduling.gateway.remote_agent import RemoteAgentTaskExecutor


class FakeA2AClient:
    def __init__(self) -> None:
        self.sent: dict[str, object] = {}
        self.card = A2AAgentCard.from_wire(
            {
                "name": "remote-reviewer",
                "description": "reviews patches",
                "url": "https://agent.example/a2a",
                "version": "2.0",
                "protocolVersion": "1.0",
                "capabilities": {
                    "streaming": True,
                    "pushNotifications": True,
                },
                "defaultInputModes": ["text/plain"],
                "defaultOutputModes": ["text/plain", "application/json"],
                "skills": [{
                    "id": "review",
                    "name": "review",
                    "tags": ["code", "review"],
                }],
                "securitySchemes": {"bearer": {}},
            },
            agent_id="remote-reviewer",
            issuer="issuer.example",
            trust_domain="org-a",
            signature="signed-card",
            signature_algorithm="JWS",
            verified=True,
            verification_method="test-jwks",
            expires_at=time.time() + 300,
        )
        self.artifact = A2AArtifact(
            artifact_id="remote-artifact-1",
            name="review.json",
            mime_type="application/json",
            digest="a" * 64,
        )
        self.message = A2AProtocolMessage(
            sequence=1,
            kind=RemoteTaskEventKind.ARTIFACT,
            task_id="a2a-task-1",
            context_id="a2a-context-1",
            status=RemoteTaskStatus.COMPLETED,
            text="review complete",
            artifacts=(self.artifact,),
        )
        self.task = A2AProtocolTask(
            task_id="a2a-task-1",
            context_id="a2a-context-1",
            status=RemoteTaskStatus.COMPLETED,
            messages=(self.message,),
            artifacts=(self.artifact,),
        )

    async def fetch_agent_card(self, agent_id: str) -> A2AAgentCard:
        assert agent_id == "remote-reviewer"
        return self.card

    async def send_message(
        self,
        request: RemoteTaskRequest,
        *,
        context_id: str,
        message: Mapping[str, object],
    ) -> A2AProtocolTask:
        self.sent = {
            "request": request,
            "context_id": context_id,
            "message": message,
        }
        return A2AProtocolTask(
            task_id="a2a-task-1",
            context_id="a2a-context-1",
            status=RemoteTaskStatus.SUBMITTED,
        )

    async def get_task(self, task_id: str) -> A2AProtocolTask:
        assert task_id == "a2a-task-1"
        return self.task

    async def cancel_task(self, task_id: str) -> A2AProtocolTask:
        return self.task

    async def list_messages(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> tuple[A2AProtocolMessage, ...]:
        del task_id, limit
        return (self.message,) if after_sequence < 1 else ()

    async def stream_messages(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
    ) -> AsyncIterator[A2AProtocolMessage]:
        if after_sequence < 1:
            yield self.message

    async def register_push(
        self,
        task_id: str,
        *,
        callback_url: str,
        nonce: str,
        expires_at: float = 0.0,
    ) -> RemotePushRegistration:
        return RemotePushRegistration(
            registration_id="push-1",
            remote_task_id=task_id,
            callback_url=callback_url,
            nonce=nonce,
            expires_at=expires_at,
        )


class BackpressuredA2AClient(FakeA2AClient):
    async def send_message(
        self,
        request: RemoteTaskRequest,
        *,
        context_id: str,
        message: Mapping[str, object],
    ) -> A2AProtocolTask:
        del request, context_id, message
        raise RemoteTaskBackpressureError(RemoteTaskAdmission(
            accepted=False,
            reason_code="remote_capacity_exhausted",
            message="try later",
            retryable=True,
            backpressure=TransportBackpressure(
                mode=CommunicationBackpressureMode.RETRY_AFTER,
                reason_code="remote_capacity_exhausted",
                retry_after_seconds=7.0,
                queue_depth_known=True,
                queue_depth=20,
                capacity_known=True,
                max_inflight=20,
            ),
        ))


def _contract() -> DelegationContract:
    return DelegationContract(
        objective="review the patch",
        task_text="review the patch",
    )


def test_agent_card_task_and_artifact_mapping() -> None:
    async def scenario() -> None:
        client = FakeA2AClient()
        transport = A2ARemoteAgentTransport(client)
        descriptor = await transport.describe("remote-reviewer")
        assert descriptor.protocol == "a2a"
        assert descriptor.update_modes == (
            RemoteTaskUpdateMode.POLLING,
            RemoteTaskUpdateMode.STREAMING,
            RemoteTaskUpdateMode.PUSH,
        )
        assert descriptor.trust_evidence is not None
        assert descriptor.trust_evidence.issuer == "issuer.example"
        assert descriptor.trust_evidence.trust_domain == "org-a"
        assert descriptor.trust_evidence.valid_at()

        request = RemoteTaskRequest(
            local_task_id="runtime-task-1",
            agent_id="remote-reviewer",
            contract=_contract(),
            context_id="context-business-1",
            idempotency_key="idem-1",
            update_mode="hybrid",
        )
        binding = await transport.submit(request)
        assert binding.remote_task_id == "a2a-task-1"
        assert binding.context_id == "a2a-context-1"
        assert binding.local_task_id == "runtime-task-1"
        assert binding.update_mode is RemoteTaskUpdateMode.HYBRID
        sent = client.sent
        message = sent["message"]
        assert isinstance(message, Mapping)
        assert message["contextId"] == "context-business-1"

        snapshot = await transport.inspect(binding)
        assert snapshot.status is RemoteTaskStatus.COMPLETED
        assert snapshot.result is not None
        assert snapshot.result.artifact_refs == (f"sha256:{'a' * 64}",)
        page = await transport.events(binding)
        assert page.events[0].kind is RemoteTaskEventKind.ARTIFACT
        assert page.events[0].artifact_refs == (f"sha256:{'a' * 64}",)

    asyncio.run(scenario())


def test_a2a_backpressure_is_returned_as_structured_receipt() -> None:
    async def scenario() -> None:
        transport = A2ARemoteAgentTransport(BackpressuredA2AClient())
        request = RemoteTaskRequest(
            local_task_id="runtime-task-backpressure",
            agent_id="remote-reviewer",
            contract=_contract(),
            idempotency_key="idem-backpressure",
        )
        receipt = await transport.submit_with_receipt(request)
        assert not receipt.accepted
        assert receipt.binding is None
        assert receipt.admission.reason_code == (
            "remote_capacity_exhausted")
        assert receipt.admission.backpressure.retry_after_seconds == 7.0
        assert receipt.admission.backpressure.queue_depth == 20
        with pytest.raises(RemoteTaskBackpressureError):
            await transport.submit(request)

    asyncio.run(scenario())


def test_a2a_submission_persists_negotiated_communication_contract() -> None:
    async def scenario() -> None:
        client = FakeA2AClient()
        client.card = replace(
            client.card,
            metadata={
                **dict(client.card.metadata),
                "communication_contract": CommunicationContract(
                    contract_id="reviewer-communication-v1",
                    semantics=CommunicationSemantics.REQUEST_STREAM,
                    order_scope=CommunicationOrderScope.NONE,
                    cursor_mode=CommunicationCursorMode.NONE,
                    event_retention_seconds=30.0,
                    supports_snapshot=False,
                ).to_dict(),
            },
        )
        requested = CommunicationContract(
            contract_id="caller-communication-v1",
            semantics=CommunicationSemantics.PERSISTENT_CHANNEL,
            order_scope=CommunicationOrderScope.TASK,
            cursor_mode=CommunicationCursorMode.TASK_SEQUENCE,
            supports_snapshot=True,
        )
        receipt = await A2ARemoteAgentTransport(
            client).submit_with_receipt(RemoteTaskRequest(
                local_task_id="runtime-task-negotiated",
                agent_id="remote-reviewer",
                contract=_contract(),
                communication_contract=requested,
            ))
        assert receipt.accepted
        assert receipt.binding is not None
        binding = receipt.binding
        assert binding.communication_contract.semantics is (
            CommunicationSemantics.REQUEST_STREAM)
        assert binding.communication_negotiation is not None
        assert not binding.communication_negotiation.compatible
        assert "semantics_downgraded" in (
            binding.communication_negotiation.reasons)
        restored = type(binding).from_mapping(binding.to_dict())
        assert restored.communication_contract == (
            binding.communication_contract)
        assert restored.communication_negotiation == (
            binding.communication_negotiation)

    asyncio.run(scenario())


def test_streaming_update_mode_still_validates_terminal_task() -> None:
    async def scenario() -> None:
        client = FakeA2AClient()
        executor = RemoteAgentTaskExecutor(
            A2ARemoteAgentTransport(client),
            "remote-reviewer",
            poll_interval=0.01,
        )
        task = RuntimeTask(
            task_id="runtime-task-2",
            turn_id="turn-2",
            message="review",
            application=ApplicationRequestFactory.from_input_source(
                "headless",
                goal="review",
            ),
            metadata={"remote_update_mode": "streaming"},
        )
        result = await executor.execute(task)
        assert result == "review complete"
        binding = executor.binding(task.task_id)
        assert binding is not None
        assert binding.communication_negotiation is not None
        assert binding.admission is not None

    asyncio.run(scenario())


def test_push_mode_registers_expiring_authenticated_callback() -> None:
    async def scenario() -> None:
        transport = A2ARemoteAgentTransport(FakeA2AClient())
        binding = await transport.submit(RemoteTaskRequest(
            local_task_id="runtime-task-push",
            agent_id="remote-reviewer",
            contract=_contract(),
            callback_url="https://caller.example/a2a/push",
            update_mode="push",
        ))
        assert binding.update_mode is RemoteTaskUpdateMode.PUSH
        assert binding.push_registration_id == "push-1"
        assert binding.callback_url == "https://caller.example/a2a/push"

    asyncio.run(scenario())


def test_push_callback_verification_rejects_invalid_and_replayed_nonce(
    tmp_path: Path,
) -> None:
    now = time.time()
    envelope = A2APushEnvelope(
        task_id="a2a-task-1",
        context_id="context-1",
        sequence=1,
        nonce="nonce-1",
        sent_at=now,
        expires_at=now + 60,
        signature="",
        payload={
            "kind": "message",
            "taskId": "a2a-task-1",
            "contextId": "context-1",
            "text": "updated",
        },
    )
    secret = b"test-secret"
    signature = hmac.new(
        secret, envelope.signature_payload(), hashlib.sha256).hexdigest()
    envelope = A2APushEnvelope.from_mapping({
        "taskId": envelope.task_id,
        "contextId": envelope.context_id,
        "sequence": envelope.sequence,
        "nonce": envelope.nonce,
        "sentAt": envelope.sent_at,
        "expiresAt": envelope.expires_at,
        "signature": signature,
        "payload": dict(envelope.payload),
    })
    verifier = A2APushVerifier(secret)
    message = verifier.verify(envelope, now=now)
    assert message.text == "updated"
    with pytest.raises(PermissionError, match="nonce"):
        verifier.verify(envelope, now=now)
    assert tmp_path.exists()
