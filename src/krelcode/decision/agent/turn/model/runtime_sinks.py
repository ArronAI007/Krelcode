"""Runtime sink registration and routing-state bookkeeping for a turn engine.

These methods only bind or forward optional observability sinks, so they live
outside the turn orchestration body: the loop keeps the sequencing, the sinks
stay a separate, mechanically testable surface.
"""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

from typing import Awaitable, Callable, Mapping, Optional

from krelcode.contracts.gateway_routing_policy import (
    RoutingTaskState,
    StepEvidenceSource,
    StepRoutingOutcome,
    StepScoreStatus,
)
from krelcode.core.messages import ToolCall
from krelcode.contracts.model_phase import ModelPhaseRecord
from krelcode.contracts.tool import DurableToolOperation
from krelcode.contracts.tool_execution import ToolExecutionResult
from krelcode.contracts.tool_invocation import ModelToolDispatch


class RuntimeSinkMixin:
    """Explicit sink registration for routing, phases and durable operations."""

    def _routing_state_key(self) -> tuple[object, ...]:
        state = self.routing_tracker.state()
        pin = state.turn_model_pin
        return (
            state.cache_epoch,
            state.cache_epoch_reason,
            state.task_family,
            pin.route_decision_id if pin is not None else "",
            pin.model_alias if pin is not None else "",
        )

    def _record_step_routing_outcome(
        self,
        outcome: StepRoutingOutcome,
    ) -> None:
        record = getattr(
            self.dependencies.llm, "record_step_outcome", None)
        if callable(record):
            record(outcome)

    async def _notify_routing_state_changed(self) -> None:
        if self._routing_state_sink is None:
            return
        await self._routing_state_sink(self.routing_tracker.state())

    def set_routing_state_sink(
        self,
        sink: Optional[
            Callable[[RoutingTaskState], Awaitable[None]]
        ],
    ) -> None:
        self._routing_state_sink = sink

    def set_model_phase_recorder(
        self,
        recorder: Optional[
            Callable[[ModelPhaseRecord], Awaitable[None]]
        ],
    ) -> None:
        self._model_phase_recorder = recorder

    async def record_model_phase(
        self,
        record: ModelPhaseRecord,
    ) -> None:
        if self._model_phase_recorder is not None:
            await self._model_phase_recorder(record)

    def set_durable_operation_recorder(
        self,
        recorder: Optional[
            Callable[
                [ToolCall, DurableToolOperation],
                Awaitable[None],
            ]
        ],
    ) -> None:
        self._durable_operation_recorder = recorder

    async def _record_durable_tool_operation(
        self,
        tool_call: ToolCall,
        operation: DurableToolOperation,
    ) -> None:
        if self._durable_operation_recorder is not None:
            await self._durable_operation_recorder(tool_call, operation)

    def set_tool_invocation_result_recorder(
        self,
        recorder: Optional[
            Callable[
                [ToolCall, ToolExecutionResult],
                Awaitable[None],
            ]
        ],
    ) -> None:
        self._tool_invocation_result_recorder = recorder

    async def _record_tool_invocation_result(
        self,
        tool_call: ToolCall,
        result: ToolExecutionResult,
    ) -> None:
        if self._tool_invocation_result_recorder is not None:
            await self._tool_invocation_result_recorder(tool_call, result)

    def set_pending_tool_dispatch_loader(
        self,
        loader: Optional[
            Callable[[int], Awaitable[ModelToolDispatch | None]]
        ],
    ) -> None:
        self._pending_tool_dispatch_loader = loader

    async def load_pending_tool_dispatch(
        self,
        step: int,
    ) -> ModelToolDispatch | None:
        if self._pending_tool_dispatch_loader is None:
            return None
        return await self._pending_tool_dispatch_loader(step)

    def restore_model_routing_state(
        self,
        state: RoutingTaskState | Mapping[str, object],
    ) -> None:
        resolved = (
            state if isinstance(state, RoutingTaskState)
            else RoutingTaskState.from_mapping(state)
        )
        self.routing_tracker.restore(resolved)
        restore = getattr(
            self.dependencies.llm, "restore_turn_model_pin", None)
        if callable(restore) and resolved.turn_model_pin is not None:
            restore(resolved.turn_model_pin)

    def mark_model_routing_cache_epoch(self, reason: str) -> None:
        self.routing_tracker.advance_cache_epoch(reason)

    def record_user_routing_feedback(
        self,
        accepted: bool,
        *,
        comment: str = "",
    ) -> StepRoutingOutcome | None:
        step = self.routing_tracker.current_step
        if step is None or not self.routing_tracker.task_id:
            return None
        step.status = (
            StepScoreStatus.ACCEPTED
            if accepted else StepScoreStatus.REJECTED
        )
        step.evidence_source = StepEvidenceSource.USER_FEEDBACK
        step.metadata["feedback_comment"] = str(comment or "")[:500]
        outcome = self.routing_tracker.current_outcome()
        if outcome is None:
            return None
        self._record_step_routing_outcome(outcome)
        return outcome

