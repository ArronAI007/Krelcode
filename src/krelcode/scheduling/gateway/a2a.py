"""A2A transport adapter with explicit Card, Task and Artifact mapping."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from dataclasses import replace
from typing import AsyncIterator, Mapping, Protocol, Sequence

from krelcode.contracts.communication import TransportBackpressure
from krelcode.contracts.communication_derivation import negotiate_communication_contract
from krelcode.contracts.a2a import A2AAgentCard, A2AProtocolMessage, A2AProtocolTask, A2APushEnvelope
from krelcode.contracts.remote_task import RemotePushRegistration, RemoteTaskError, RemoteTaskEvent, RemoteTaskEventPage, RemoteTaskResult, RemoteTaskSnapshot, select_remote_update_mode
from krelcode.contracts.remote_update import RemoteTaskUpdateMode
from krelcode.contracts.remote_wire import RemoteTaskAdmission, RemoteTaskBackpressureError, RemoteTaskControl, RemoteTaskEventKind, RemoteTaskStatus
from krelcode.contracts.remote_agent import RemoteAgentDescriptor, RemoteTaskBinding, RemoteTaskRequest, RemoteTaskSubmissionReceipt


class A2AProtocolClientPort(Protocol):
    async def fetch_agent_card(self, agent_id: str) -> A2AAgentCard: ...

    async def send_message(
        self,
        request: RemoteTaskRequest,
        *,
        context_id: str,
        message: Mapping[str, object],
    ) -> A2AProtocolTask: ...

    async def get_task(self, task_id: str) -> A2AProtocolTask: ...

    async def cancel_task(self, task_id: str) -> A2AProtocolTask: ...

    async def list_messages(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> tuple[A2AProtocolMessage, ...]: ...

    def stream_messages(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
    ) -> AsyncIterator[A2AProtocolMessage]: ...

    async def register_push(
        self,
        task_id: str,
        *,
        callback_url: str,
        nonce: str,
        expires_at: float = 0.0,
    ) -> RemotePushRegistration: ...


class A2ATrustError(PermissionError):
    pass


class A2APushReplayStorePort(Protocol):
    def claim(self, nonce: str, *, expires_at: float) -> bool: ...


class InMemoryA2APushReplayStore:
    def __init__(self) -> None:
        self._nonces: set[str] = set()

    def claim(self, nonce: str, *, expires_at: float) -> bool:
        del expires_at
        if nonce in self._nonces:
            return False
        self._nonces.add(nonce)
        return True


class A2ARemoteAgentTransport:
    """Map standard A2A concepts onto Krelcode's remote task boundary."""

    def __init__(
        self,
        client: A2AProtocolClientPort,
        *,
        require_trusted_cards: bool = True,
        poll_interval: float = 0.2,
    ) -> None:
        self.client = client
        self.require_trusted_cards = bool(require_trusted_cards)
        self.poll_interval = max(0.01, float(poll_interval))

    async def describe(self, agent_id: str) -> RemoteAgentDescriptor:
        card = await self.client.fetch_agent_card(agent_id)
        descriptor = card.to_remote_descriptor()
        if (
            self.require_trusted_cards
            and (
                descriptor.trust_evidence is None
                or not descriptor.trust_evidence.valid_at()
            )
        ):
            descriptor = replace(descriptor, healthy=False)
        return descriptor

    async def submit(self, request: RemoteTaskRequest) -> RemoteTaskBinding:
        receipt = await self.submit_with_receipt(request)
        if not receipt.accepted or receipt.binding is None:
            raise RemoteTaskBackpressureError(receipt.admission)
        return receipt.binding

    async def submit_with_receipt(
        self,
        request: RemoteTaskRequest,
    ) -> RemoteTaskSubmissionReceipt:
        descriptor = await self.describe(request.agent_id)
        if self.require_trusted_cards and not descriptor.healthy:
            raise A2ATrustError(
                f"A2A Agent Card 未通过信任验证: {request.agent_id}")
        update_mode = select_remote_update_mode(
            request.update_mode,
            descriptor.update_modes,
            callback_available=bool(request.callback_url),
        )
        negotiation = negotiate_communication_contract(
            descriptor.communication_contract,
            request.communication_contract,
            selected_update_mode=update_mode.value,
        )
        effective_contract = negotiation.effective_contract
        context_id = request.context_id or f"a2a-context:{request.local_task_id}"
        message = {
            "messageId": (
                request.idempotency_key
                or f"a2a-message:{request.local_task_id}"),
            "role": "user",
            "contextId": context_id,
            "parts": [{
                "kind": "text",
                "text": request.contract.task,
            }],
            "metadata": {
                "local_task_id": request.local_task_id,
                "idempotency_key": request.idempotency_key,
                "data_scope": list(request.data_scope),
            },
        }
        try:
            task = await self.client.send_message(
                request,
                context_id=context_id,
                message=message,
            )
        except RemoteTaskBackpressureError as exc:
            return RemoteTaskSubmissionReceipt(
                accepted=False,
                admission=exc.admission,
                metadata={"update_mode": update_mode.value},
            )
        admission = RemoteTaskAdmission(
            accepted=True,
            reason_code="accepted",
            retryable=False,
            backpressure=TransportBackpressure(
                capacity_known=effective_contract.max_inflight > 0,
                max_inflight=effective_contract.max_inflight,
            ),
        )
        binding = RemoteTaskBinding(
            local_task_id=request.local_task_id,
            remote_task_id=task.task_id,
            agent_id=request.agent_id,
            protocol="a2a",
            principal_id=request.principal_id,
            session_id=request.session_id,
            context_id=task.context_id or context_id,
            trace_id=request.trace_id,
            traceparent=request.traceparent,
            trace_state=dict(request.trace_state),
            idempotency_key=request.idempotency_key,
            update_mode=update_mode,
            communication_contract=effective_contract,
            communication_negotiation=negotiation,
            admission=admission,
            callback_url=request.callback_url,
            metadata={
                **dict(request.metadata),
                "a2a_protocol_version": str(
                    descriptor.metadata.get("protocol_version") or ""),
            },
        )
        if (
            update_mode is RemoteTaskUpdateMode.PUSH
            and request.callback_url
        ):
            registration = await self.register_push(
                binding,
                callback_url=request.callback_url,
                nonce=f"a2a-push:{request.local_task_id}",
            )
            binding = replace(
                binding,
                push_registration_id=registration.registration_id,
            )
        return RemoteTaskSubmissionReceipt(
            accepted=True,
            admission=admission,
            binding=binding,
            metadata={"update_mode": update_mode.value},
        )

    async def inspect(self, binding: RemoteTaskBinding) -> RemoteTaskSnapshot:
        task = await self.client.get_task(binding.remote_task_id)
        advanced = replace(
            binding,
            context_id=task.context_id or binding.context_id,
            updated_at=time.time(),
        )
        artifacts = tuple(
            artifact.content_addressed_id for artifact in task.artifacts)
        summary = next((
            message.text for message in reversed(task.messages)
            if message.text
        ), "")
        result = (
            RemoteTaskResult(
                status=task.status,
                summary=summary,
                artifact_refs=artifacts,
                metadata={
                    "context_id": advanced.context_id,
                    "a2a_task_id": advanced.remote_task_id,
                },
            )
            if RemoteTaskStatus(task.status).terminal else None
        )
        error = (
            RemoteTaskError(
                category="a2a_task_failed",
                message=summary or RemoteTaskStatus(task.status).value,
            )
            if RemoteTaskStatus(task.status) in {
                RemoteTaskStatus.FAILED,
                RemoteTaskStatus.CANCELLED,
                RemoteTaskStatus.REJECTED,
                RemoteTaskStatus.LOST,
            } else None
        )
        return RemoteTaskSnapshot(
            binding=advanced,
            status=task.status,
            message=summary,
            result=result,
            error=error,
            updated_at=task.updated_at or time.time(),
            metadata={
                "context_id": advanced.context_id,
                "artifact_count": len(task.artifacts),
            },
        )

    async def events(
        self,
        binding: RemoteTaskBinding,
        *,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> RemoteTaskEventPage:
        cursor = max(binding.event_cursor, int(after_sequence))
        messages = await self.client.list_messages(
            binding.remote_task_id,
            after_sequence=cursor,
            limit=limit,
        )
        events = tuple(
            self._event(binding, message) for message in messages
        )
        latest = max(
            [cursor, *(message.sequence for message in messages)])
        return RemoteTaskEventPage(
            binding=binding.advance(latest),
            events=events,
            latest_sequence=latest,
            requested_after_sequence=cursor,
            retained_from_sequence=int(str(
                binding.metadata.get("retained_from_sequence") or 0)),
            has_more=len(messages) >= max(1, int(limit)),
            snapshot_required=bool(
                binding.metadata.get("snapshot_required", False)),
        )

    async def stream_events(
        self,
        binding: RemoteTaskBinding,
        *,
        after_sequence: int = 0,
    ) -> AsyncIterator[RemoteTaskEventPage]:
        cursor = max(binding.event_cursor, int(after_sequence))
        async for message in self.client.stream_messages(
            binding.remote_task_id,
            after_sequence=cursor,
        ):
            if message.sequence <= cursor:
                continue
            requested_after_sequence = cursor
            cursor = message.sequence
            yield RemoteTaskEventPage(
                binding=binding.advance(cursor),
                events=(self._event(binding, message),),
                latest_sequence=cursor,
                requested_after_sequence=requested_after_sequence,
                retained_from_sequence=int(str(
                    binding.metadata.get("retained_from_sequence") or 0)),
            )

    async def register_push(
        self,
        binding: RemoteTaskBinding,
        *,
        callback_url: str,
        nonce: str,
        expires_at: float = 0.0,
    ) -> RemotePushRegistration:
        return await self.client.register_push(
            binding.remote_task_id,
            callback_url=callback_url,
            nonce=nonce,
            expires_at=expires_at,
        )

    async def control(
        self,
        binding: RemoteTaskBinding,
        action: RemoteTaskControl | str,
    ) -> RemoteTaskSnapshot:
        control = RemoteTaskControl(action)
        if control not in {
            RemoteTaskControl.CANCEL,
            RemoteTaskControl.RETRY,
        }:
            raise ValueError(
                f"A2A 当前只映射 cancel/retry: {control.value}")
        if control is RemoteTaskControl.RETRY:
            raise ValueError("A2A retry 必须由调用方创建新 Task/Message")
        await self.client.cancel_task(binding.remote_task_id)
        return await self.inspect(binding)

    async def wait(
        self,
        binding: RemoteTaskBinding,
        *,
        timeout: float | None = None,
    ) -> RemoteTaskSnapshot:
        deadline = (
            time.time() + max(0.0, timeout)
            if timeout is not None else None)
        while True:
            snapshot = await self.inspect(binding)
            if snapshot.terminal:
                return snapshot
            if deadline is not None and time.time() >= deadline:
                return snapshot
            await asyncio.sleep(self.poll_interval)

    @staticmethod
    def _event(
        binding: RemoteTaskBinding,
        message: A2AProtocolMessage,
    ) -> RemoteTaskEvent:
        return RemoteTaskEvent(
            remote_task_id=binding.remote_task_id,
            sequence=message.sequence,
            kind=message.kind,
            status=message.status,
            message=message.text,
            artifact_refs=tuple(
                artifact.content_addressed_id
                for artifact in message.artifacts),
            error_code=message.error_code,
            data={
                **dict(message.data),
                "context_id": message.context_id or binding.context_id,
                "a2a_artifacts": [
                    artifact.to_artifact_ref(
                        task_id=binding.local_task_id,
                        session_id=binding.session_id,
                    ).as_dict()
                    for artifact in message.artifacts
                ],
            },
            created_at=message.created_at,
        )


class A2APushVerifier:
    """Verify signed, expiring, non-replayable A2A push callbacks."""

    def __init__(
        self,
        secret: bytes,
        *,
        max_age_seconds: float = 300.0,
        replay_store: A2APushReplayStorePort | None = None,
    ) -> None:
        if not secret:
            raise ValueError("A2A push verifier 需要 secret")
        self.secret = secret
        self.max_age_seconds = max(1.0, float(max_age_seconds))
        self.replay_store = replay_store or InMemoryA2APushReplayStore()

    def verify(
        self,
        envelope: A2APushEnvelope,
        *,
        now: float | None = None,
    ) -> A2AProtocolMessage:
        current = time.time() if now is None else float(now)
        if envelope.expires_at and current >= envelope.expires_at:
            raise PermissionError("A2A push 已过期")
        if abs(current - envelope.sent_at) > self.max_age_seconds:
            raise PermissionError("A2A push 时间窗无效")
        expected = hmac.new(
            self.secret,
            envelope.signature_payload(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, envelope.signature):
            raise PermissionError("A2A push 签名无效")
        if not self.replay_store.claim(
            envelope.nonce, expires_at=envelope.expires_at
        ):
            raise PermissionError("A2A push nonce 已使用")
        return A2AProtocolMessage.from_mapping(
            envelope.payload,
            sequence=envelope.sequence,
        )


__all__ = [
    "A2AProtocolClientPort",
    "A2APushReplayStorePort",
    "A2APushVerifier",
    "A2ARemoteAgentTransport",
    "A2ARemoteTransport",
    "A2ATrustError",
    "InMemoryA2APushReplayStore",
]

A2ARemoteTransport = A2ARemoteAgentTransport
