"""Message queueing, visibility and delivery attempts."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Mapping, Protocol, Sequence

from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort, RuntimeTaskHandle, RuntimeTaskRuntimePort
from ....contracts.communication import (
    CommunicationContract,
    CommunicationNegotiation,
    TransportDisposition,
)
from krelcode.contracts.communication_derivation import negotiate_communication_contract
from ....contracts.team_governance import (
    TeamSpanLink,
    TeamTraceContext,
)
from krelcode.contracts.plan import PlanRevision
from ....contracts.delegation_primitives import DelegationKnownContext
from ....contracts.team_store import TeamStorePort
from ....contracts.team import (
    TeamCompletionProjection,
    TeamConflict,
    TeamConflictStatus,
    TeamContextView,
    TeamFinding,
    TeamFindingSeverity,
    TeamFindingStatus,
    TeamHandoff,
    TeamManifest,
    TeamMember,
    MemberAdapterManifest,
    MemberAdapterProbe,
    MemberAvailability,
    TeamArtifactDelivery,
    TeamMessage,
    TeamMessageTransportReceipt,
    TeamMessageKind,
    TeamState,
    TeamStatus,
    TeamMemberRuntimeBinding,
    TeamTopology,
    TeamInterface,
    TeamMembershipRevision,
    TeamMembershipStatus,
    TeamWorkItem,
    TeamWorkItemStatus,
    TeamMessageVisibility,
    TeamReviewDecision,
    TeamRevision,
    TeamRevisionKind,
    TeamRoleDefinition,
    TeamStopAction,
    TeamStopDecision,
    WorkItemAssignment,
    WorkItemBlocker,
    WorkItemBlockerKind,
    WorkItemBlockerStatus,
    WorkItemInputArtifactBinding,
    WorkItemOutputArtifactBinding,
    WorkItemReview,
    WorkItemRun,
    WorkItemRunReason,
    WorkItemRunStatus,
    TopologySelectionContext,
)
from .team_routing import (
    TeamDynamicRouter,
    TeamRoutingDecision,
    TeamRoutingProposal,
)
from .team_topology import TeamTopologyPolicy
from .team_authority import (
    build_authority_snapshot,
    intersect_authority,
)
from .team_metrics import TeamMetricsReport, build_team_metrics

from .team_ports import (
    TeamCoordinationHost,
    MemberPreflightResult,
    NoEligibleTeamMember,
    TeamArtifactPublisherPort,
    TeamMemberAdapterRegistryPort,
    TeamMessageTransportPort,
    TeamRuntimeSubmission,
    TeamSubmissionFactoryPort,
)



class TeamMessageOpsMixin(TeamCoordinationHost):
        def queue_message(self, message: TeamMessage) -> TeamMessage:
            state = self.state(message.team_id)
            self._validate_message_visibility(state, message)
            self.store.mutate(
                message.team_id,
                lambda value: self._append_message(value, message),
            )
            return message


        def message_visible_to(
            self,
            team_id: str,
            message_id: str,
            member_id: str,
        ) -> bool:
            state = self.state(team_id)
            message = next((
                item for item in state.messages
                if item.message_id == message_id
            ), None)
            if message is None:
                return False
            return self._member_can_see_message(
                state, message, member_id)


        async def deliver_pending(
            self,
            team_id: str,
            transport: TeamMessageTransportPort,
            *,
            now: float | None = None,
            max_attempts: int = 3,
            backoff_seconds: float = 1.0,
        ) -> tuple[str, ...]:
            state = self.state(team_id)
            current = time.time() if now is None else float(now)
            delivered: list[str] = []
            for message in state.messages:
                if not message.pending:
                    continue
                if message.retry_at and message.retry_at > current:
                    continue

                def begin(value: TeamState) -> TeamState:
                    return replace(
                        value,
                        messages=tuple(
                            item.begin_delivery()
                            if item.message_id == message.message_id else item
                            for item in value.messages
                        ),
                        updated_at=time.time(),
                    )

                state = self.store.mutate(team_id, begin)
                attempted = next(
                    item for item in state.messages
                    if item.message_id == message.message_id)
                try:
                    response = await transport.send(attempted)
                    receipt = (
                        response
                        if isinstance(response, TeamMessageTransportReceipt)
                        else TeamMessageTransportReceipt(
                            receipt_id=response,
                            disposition=TransportDisposition.DELIVERED,
                        )
                    )
                    disposition = TransportDisposition(receipt.disposition)
                except Exception as exc:
                    retry_at = (
                        current
                        + max(0.0, float(backoff_seconds))
                        * (2 ** max(0, attempted.delivery_attempt - 1))
                    )

                    def mark_failed(value: TeamState) -> TeamState:
                        return replace(
                            value,
                            messages=tuple(
                                item.mark_delivery_failed(
                                    f"{type(exc).__name__}: {exc}",
                                    retry_at=retry_at,
                                    max_attempts=max_attempts,
                                )
                                if item.message_id == message.message_id else item
                                for item in value.messages
                            ),
                            updated_at=time.time(),
                        )

                    state = self.store.mutate(team_id, mark_failed)
                    continue
                if disposition in {
                    TransportDisposition.THROTTLED,
                    TransportDisposition.ACCEPTED,
                    TransportDisposition.UNKNOWN,
                }:
                    suggested = receipt.backpressure.retry_after_seconds
                    retry_at = current + (
                        suggested
                        if suggested > 0.0
                        else max(0.0, float(backoff_seconds))
                        * (2 ** max(
                            0, attempted.delivery_attempt - 1))
                    )

                    def mark_backpressure(value: TeamState) -> TeamState:
                        return replace(
                            value,
                            messages=tuple(
                                item.mark_delivery_failed(
                                    (
                                        f"delivery_{disposition.value}:"
                                        f"{receipt.backpressure.reason_code}"
                                    ),
                                    retry_at=retry_at,
                                    max_attempts=max_attempts,
                                    receipt=receipt,
                                )
                                if item.message_id == message.message_id else item
                                for item in value.messages
                            ),
                            updated_at=time.time(),
                        )

                    state = self.store.mutate(team_id, mark_backpressure)
                    continue
                if disposition is TransportDisposition.REJECTED:
                    def mark_rejected(value: TeamState) -> TeamState:
                        return replace(
                            value,
                            messages=tuple(
                                item.mark_delivery_rejected(
                                    (
                                        "delivery_rejected:"
                                        f"{receipt.backpressure.reason_code}"
                                    ),
                                    receipt=receipt,
                                )
                                if item.message_id == message.message_id else item
                                for item in value.messages
                            ),
                            updated_at=time.time(),
                        )

                    self.store.mutate(team_id, mark_rejected)
                    continue
                delivered.append(message.message_id)

                def mark_delivered(value: TeamState) -> TeamState:
                    return replace(
                        value,
                        messages=tuple(
                            item.mark_delivered(
                                receipt, now=current)
                            if item.message_id == message.message_id else item
                            for item in value.messages
                        ),
                        updated_at=time.time(),
                    )

                state = self.store.mutate(
                    team_id,
                    mark_delivered,
                )
            return tuple(delivered)


        def _validate_message_visibility(
            self,
            state: TeamState,
            message: TeamMessage,
        ) -> None:
            visibility = TeamMessageVisibility(message.visibility)
            if visibility is TeamMessageVisibility.TEAM:
                return
            if visibility is TeamMessageVisibility.WORK_ITEM:
                item = state.work_item(message.work_item_id)
                if item is None:
                    raise ValueError(
                        f"消息 WorkItem 不存在: {message.work_item_id}")
            elif visibility is TeamMessageVisibility.PARTICIPANTS:
                if not message.visible_member_ids:
                    raise ValueError("participants visibility 需要成员列表")
            elif visibility is TeamMessageVisibility.INTERFACE:
                interface = state.interface(message.interface_id)
                if interface is None or not interface.can_message:
                    raise PermissionError("TeamInterface 不允许消息")
            if not self._member_can_see_message(
                state, message, message.recipient_member_id
            ):
                raise PermissionError(
                    f"{message.recipient_member_id} 不可见该消息")


        def _member_can_see_message(
            self,
            state: TeamState,
            message: TeamMessage,
            member_id: str,
        ) -> bool:
            visibility = TeamMessageVisibility(message.visibility)
            if visibility is TeamMessageVisibility.TEAM:
                return True
            if visibility is TeamMessageVisibility.PARTICIPANTS:
                return member_id in message.visible_member_ids
            if visibility is TeamMessageVisibility.INTERFACE:
                interface = state.interface(message.interface_id)
                return (
                    interface is not None
                    and interface.can_message
                    and interface.includes(member_id)
                )
            if visibility is TeamMessageVisibility.WORK_ITEM:
                item = state.work_item(message.work_item_id)
                if item is None:
                    return False
                visible = {
                    *item.assignment.participants,
                    item.owner_member_id,
                    *message.visible_member_ids,
                }
                return member_id in visible
            return False


        @staticmethod
        def _append_message(
            state: TeamState,
            message: TeamMessage,
        ) -> TeamState:
            if message.deduplication_key and any(
                item.deduplication_key == message.deduplication_key
                for item in state.messages
            ):
                return state
            return replace(
                state,
                messages=(*state.messages, message),
                updated_at=time.time(),
            )
