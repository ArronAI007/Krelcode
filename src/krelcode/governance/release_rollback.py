"""Coordinate release stop, task settlement and residual reporting."""

from __future__ import annotations

from ..contracts.release_lifecycle import ReleaseTargetStatus
from ..contracts.release_rollback import (
    ReleaseRollbackReport,
    ReleaseRollbackRuntimePort,
    ReleaseRollbackRuntimeSnapshot,
    RollbackBudgetSummary,
    RollbackPhaseStatus,
    RollbackSideEffectSummary,
    RollbackTaskMode,
)
from .release_control import ReleaseControlPlane


class ReleaseRollbackOrchestrator:
    def __init__(
        self,
        control: ReleaseControlPlane,
        runtime: ReleaseRollbackRuntimePort,
    ) -> None:
        self.control = control
        self.runtime = runtime

    async def execute(
        self,
        batch_id: str,
        *,
        actor: str,
        reason: str,
        mode: RollbackTaskMode | str = RollbackTaskMode.CANCEL,
    ) -> ReleaseRollbackReport:
        selected_mode = RollbackTaskMode(mode)
        _batch, plan = self.control.rollback(
            batch_id,
            actor=actor,
            reason=reason,
        )
        try:
            runtime = await self.runtime.prepare_release_rollback(
                batch_id,
                mode=selected_mode,
            )
        except Exception as exc:
            runtime = ReleaseRollbackRuntimeSnapshot(
                batch_id=batch_id,
                running_task_ids=("unknown",),
                side_effects=RollbackSideEffectSummary(unknown=1),
                budget=RollbackBudgetSummary(status="unknown"),
                errors=(f"{type(exc).__name__}: {exc}",),
            )
        acknowledgements = self.control.acknowledgements(batch_id)
        reported_targets = {item.target_id for item in acknowledgements}
        pending_targets = tuple(sorted(
            item.target_id for item in acknowledgements
            if item.status is not ReleaseTargetStatus.ROLLED_BACK
            and item.target_id in reported_targets
        ))
        tasks_settled = not runtime.running_task_ids and not runtime.errors
        effects_reviewed = not runtime.side_effects.residual
        budget_settled = runtime.budget.resolved
        targets_confirmed = not pending_targets
        phases = {
            "traffic_stopped": RollbackPhaseStatus.COMPLETED,
            "tasks_settled": (
                RollbackPhaseStatus.COMPLETED
                if tasks_settled else RollbackPhaseStatus.UNKNOWN),
            "side_effects_reviewed": (
                RollbackPhaseStatus.COMPLETED
                if effects_reviewed else RollbackPhaseStatus.UNKNOWN),
            "budget_settled": (
                RollbackPhaseStatus.COMPLETED
                if budget_settled else RollbackPhaseStatus.UNKNOWN),
            "config_restore_recorded": RollbackPhaseStatus.COMPLETED,
            "targets_confirmed": (
                RollbackPhaseStatus.COMPLETED
                if targets_confirmed else RollbackPhaseStatus.PENDING),
        }
        complete = all(
            value is RollbackPhaseStatus.COMPLETED
            for value in phases.values()
        )
        return ReleaseRollbackReport(
            batch_id=batch_id,
            mode=selected_mode,
            plan=plan,
            runtime=runtime,
            phases=phases,
            complete=complete,
            residual_task_ids=runtime.running_task_ids,
            target_ids_pending_confirmation=pending_targets,
            metadata={
                "config_restore_scope": "recorded_transition_only",
                "business_outcome_rolled_back": False,
                "actor": actor,
                "reason": reason,
            },
        )


__all__ = ["ReleaseRollbackOrchestrator"]
