"""Project Harness events into deterministic model-routing evidence."""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Mapping

from krelcode.contracts.gateway_routing_policy import (
    ModelRouteTier,
    RoutingTaskState,
    StepEvidenceSource,
    StepRoutingOutcome,
    StepRoutingSignals,
    StepScoreStatus,
    TurnModelPin,
)
from krelcode.core.events import AcceptanceEvaluated, ModelRouteSelected, RecoveryDecided, RunCancelled, RunFinished, RunFailed, RunStarted, StepStarted, ToolCallCompleted
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import CompactionRehydrated, ContextCompressed, ContextMicrocompacted
from krelcode.decision.agent.turn.assemble.acceptance import is_test_command


_HIGH_RISK_TASKS = frozenset({
    "security_review",
    "database_migration",
})
_DESIGN_TASKS = frozenset({
    "feature_implementation",
    "refactor",
    "database_migration",
    "security_review",
})


@dataclass
class _StepRecord:
    step_number: int
    step_id: str
    status: StepScoreStatus = StepScoreStatus.UNSCORED
    evidence_source: StepEvidenceSource = StepEvidenceSource.NONE
    return_to_premium: bool = False
    rework: bool = False
    route_tier: ModelRouteTier = ModelRouteTier.STANDARD
    model_route_id: str = ""
    route_decision_id: str = ""
    routing_plan_id: str = ""
    routing_plan_version: str = ""
    metadata: dict[str, object] = field(default_factory=dict)


class HarnessRoutingTracker:
    """Content-light routing state derived from real Harness facts."""

    def __init__(self) -> None:
        self.task_id = ""
        self.session_id = ""
        self.turn_id = ""
        self.tenant_id = ""
        self.task_family = ""
        self.task_type = ""
        self.cache_epoch = "0"
        self.cache_epoch_reason = "initial"
        self.current_step: _StepRecord | None = None
        self.previous_step: _StepRecord | None = None
        self.current_route: Mapping[str, object] = {}
        self.turn_model_pin: TurnModelPin | None = None
        self._last_outcome: StepRoutingOutcome | None = None
        self._restored = False
        self._task_high_risk = False
        self._task_requires_design = False
        self._unknown_root_cause = False

    def set_task_context(
        self,
        *,
        task_type: str = "",
        task_family: str = "",
        high_risk: bool = False,
        requires_design_judgement: bool = False,
    ) -> None:
        self.task_type = str(task_type or "").strip()
        self.task_family = str(task_family or "").strip()
        self._task_high_risk = bool(
            high_risk or self.task_type in _HIGH_RISK_TASKS)
        self._task_requires_design = bool(
            requires_design_judgement
            or self.task_type in _DESIGN_TASKS)

    def restore(self, state: RoutingTaskState) -> None:
        self.turn_model_pin = state.turn_model_pin
        self.cache_epoch = state.cache_epoch or "0"
        self.cache_epoch_reason = (
            state.cache_epoch_reason or "restored")
        self.task_family = state.task_family or self.task_family
        self._restored = True

    def advance_cache_epoch(self, reason: str) -> None:
        try:
            value = int(self.cache_epoch)
        except ValueError:
            value = 0
        self.cache_epoch = str(value + 1)
        self.cache_epoch_reason = str(reason or "manual")
        self.turn_model_pin = None

    def signals(self, step: int) -> StepRoutingSignals:
        step_id = self._step_id(step)
        previous = self.previous_step
        previous_status = (
            previous.status if previous is not None else
            StepScoreStatus.UNSCORED
        )
        unresolved = bool(
            previous is not None
            and previous.status is StepScoreStatus.REJECTED
        )
        likely_simple = bool(
            previous is not None
            and previous.status is StepScoreStatus.ACCEPTED
            and not unresolved
            and not getattr(self, "_task_requires_design", False)
            and not getattr(self, "_task_high_risk", False)
        )
        return StepRoutingSignals(
            step_id=step_id,
            previous_step_status=previous_status,
            likely_simple=likely_simple,
            unresolved_dependency=unresolved,
            requires_design_judgement=bool(
                getattr(self, "_task_requires_design", False)),
            requires_unknown_root_cause=bool(
                getattr(self, "_unknown_root_cause", False)),
            is_error_recovery=bool(
                previous is not None
                and previous.status is StepScoreStatus.REJECTED),
            high_risk=bool(getattr(self, "_task_high_risk", False)),
            cache_epoch=self.cache_epoch,
            task_family=self.task_family,
            evidence_source=(
                previous.evidence_source
                if previous is not None else StepEvidenceSource.NONE
            ),
        )

    def observe(
        self, event: AgentEvent
    ) -> tuple[StepRoutingOutcome, ...]:
        completed: list[StepRoutingOutcome] = []
        if isinstance(event, RunStarted):
            self._begin_turn(event)
        elif isinstance(event, StepStarted):
            if self.current_step is not None:
                self.previous_step = self.current_step
                completed.extend(self._outcomes_for(self.current_step))
            self.current_step = _StepRecord(
                step_number=max(1, int(event.step)),
                step_id=self._step_id(event.step),
            )
            self._unknown_root_cause = False
        elif isinstance(event, ToolCallCompleted):
            completed.extend(self._observe_tool(event))
        elif isinstance(event, RecoveryDecided):
            completed.extend(self._observe_recovery(event))
        elif isinstance(event, AcceptanceEvaluated):
            completed.extend(self._observe_acceptance(event))
        elif isinstance(event, ModelRouteSelected):
            completed.extend(self._observe_model_route(event))
        elif isinstance(event, ContextMicrocompacted):
            self.advance_cache_epoch("context_microcompact")
        elif isinstance(event, ContextCompressed):
            self.advance_cache_epoch("context_compression")
        elif isinstance(event, CompactionRehydrated):
            self.advance_cache_epoch("context_rehydration")
        elif isinstance(event, (RunCancelled, RunFinished, RunFailed)):
            if self.current_step is not None:
                completed.extend(self._outcomes_for(self.current_step))
        if completed:
            self._last_outcome = completed[-1]
        return tuple(completed)

    def state(self) -> RoutingTaskState:
        return RoutingTaskState(
            turn_model_pin=self.turn_model_pin,
            cache_epoch=self.cache_epoch,
            cache_epoch_reason=self.cache_epoch_reason,
            task_family=self.task_family,
            updated_at=time.time(),
        )

    def current_outcome(self) -> StepRoutingOutcome | None:
        if self.current_step is None or not self.task_id:
            return None
        return self._outcome(self.current_step)

    def _begin_turn(self, event: RunStarted) -> None:
        self.turn_id = event.turn_id
        self.session_id = event.session_id
        self.task_id = (
            event.business_task_id
            or event.runtime_execution_id
            or event.task_id
        )
        if not self.cache_epoch_reason.startswith("restored") or not self._restored:
            self.advance_cache_epoch("new_turn")
        self._restored = False
        self.current_step = None
        self.previous_step = None
        self.current_route = {}
        self.turn_model_pin = None

    def _observe_tool(
        self, event: ToolCallCompleted
    ) -> tuple[StepRoutingOutcome, ...]:
        step = self.current_step
        if step is None:
            return ()
        arguments = dict(getattr(event.tool_call, "arguments", {}) or {})
        command = str(
            event.data.get("command")
            or arguments.get("command")
            or ""
        )
        test = is_test_command(command)
        if event.is_error:
            step.status = StepScoreStatus.REJECTED
            step.evidence_source = (
                StepEvidenceSource.TEST
                if test else StepEvidenceSource.TOOL_RESULT
            )
            self._unknown_root_cause = True
            return self._event_outcome(step)
        if test:
            step.status = StepScoreStatus.ACCEPTED
            step.evidence_source = StepEvidenceSource.TEST
            self._unknown_root_cause = False
            return self._event_outcome(step)
        return ()

    def _observe_recovery(
        self, event: RecoveryDecided
    ) -> tuple[StepRoutingOutcome, ...]:
        step = self.current_step
        if step is None:
            return ()
        step.status = StepScoreStatus.REJECTED
        step.evidence_source = StepEvidenceSource.RECOVERY
        self._unknown_root_cause = bool(
            event.requires_replan
            or event.failure_class in {
                "no_progress",
                "repeated_exploration",
                "internal",
            }
        )
        return self._event_outcome(step)

    def _observe_acceptance(
        self, event: AcceptanceEvaluated
    ) -> tuple[StepRoutingOutcome, ...]:
        step = self.current_step
        if step is None:
            return ()
        status = str(event.acceptance.get("status") or "").lower()
        if status == "passed":
            step.status = StepScoreStatus.ACCEPTED
        elif status == "failed":
            step.status = StepScoreStatus.REJECTED
        else:
            step.status = StepScoreStatus.UNSCORED
        step.evidence_source = StepEvidenceSource.VERIFIER
        return self._event_outcome(step)

    def _observe_model_route(
        self, event: ModelRouteSelected
    ) -> tuple[StepRoutingOutcome, ...]:
        route = event.model_route
        self.current_route = dict(route)
        current = self.current_step
        if current is not None:
            current.route_tier = ModelRouteTier(
                str(route.get("route_tier") or "standard"))
            current.model_route_id = str(route.get("selected_model") or "")
            current.route_decision_id = str(
                route.get("route_decision_id") or "")
            current.routing_plan_id = str(
                route.get("routing_plan_id") or "")
            current.routing_plan_version = str(
                route.get("routing_plan_version") or "")
            current.metadata["routing_mode"] = str(
                route.get("routing_mode") or "")
        previous = self.previous_step
        if (
            previous is not None
            and previous.status is StepScoreStatus.REJECTED
            and ModelRouteTier(
                str(route.get("route_tier") or "standard"))
            is ModelRouteTier.PREMIUM
        ):
            previous.return_to_premium = True
            previous.rework = True
            return self._event_outcome(previous)
        return ()

    def _outcomes_for(
        self, step: _StepRecord
    ) -> tuple[StepRoutingOutcome, ...]:
        return self._event_outcome(step)

    def _event_outcome(
        self, step: _StepRecord
    ) -> tuple[StepRoutingOutcome, ...]:
        return (self._outcome(step),) if self.task_id else ()

    def _outcome(self, step: _StepRecord) -> StepRoutingOutcome:
        return StepRoutingOutcome(
            task_id=self.task_id,
            step_id=step.step_id,
            status=step.status,
            route_decision_id=step.route_decision_id,
            tenant_id=self.tenant_id,
            turn_id=self.turn_id,
            session_id=self.session_id,
            model_route_id=step.model_route_id,
            routing_plan_id=step.routing_plan_id,
            routing_plan_version=step.routing_plan_version,
            task_family=self.task_family,
            tier=step.route_tier,
            evidence_source=(
                step.evidence_source
                if step.status is StepScoreStatus.UNSCORED
                else step.evidence_source
            ),
            return_to_premium=step.return_to_premium,
            rework=step.rework,
            cost_usd=0.0,
            cost_known=False,
            metadata={
                **dict(step.metadata),
                "step_number": step.step_number,
                "source": "harness_events",
            },
        )

    def _step_id(self, step: int) -> str:
        return f"{self.turn_id or 'turn'}:step:{max(1, int(step))}"


def task_family_key(
    *,
    project_id: str,
    task_type: str,
    workspace_id: str = "",
) -> str:
    project = str(project_id or workspace_id or "local").strip()
    task = str(task_type or "general").strip()
    return f"{project}:{task}"


__all__ = ["HarnessRoutingTracker", "task_family_key"]
