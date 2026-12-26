"""Acceptance evaluation and usage attribution for one turn."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

from typing import Mapping, Optional

from krelcode.contracts.acceptance import AcceptanceResult
from krelcode.contracts.attribution import UsageAttribution
from krelcode.contracts.storage_scope import StorageAccessScope
from krelcode.decision.agent.turn.assemble.contract_gate import evaluate_contract_acceptance
from krelcode.contracts.attribution import stable_project_id


class AcceptanceTurnMixin:
    """Turn-level acceptance evaluation and usage attribution basis."""

    async def _evaluate_acceptance(
        self,
        text: str,
    ) -> Optional[AcceptanceResult]:
        grant = self.tool_context.runtime.capability_grant
        principal = self.tool_context.principal
        enterprise_policy = getattr(self, "enterprise_policy", None)
        attribution = self.usage_attribution()
        artifact_scope = StorageAccessScope(
            tenant_id=attribution.tenant_id,
            principal_id=attribution.principal_id,
            project_id=attribution.project_id,
            workspace_id=attribution.workspace_id,
            agent_id=attribution.agent_id,
            session_id=str(self.tool_context.runtime.session_id or ""),
            task_id=attribution.task_id,
            execution_id=str(self.tool_context.runtime.turn_id or ""),
            strict=bool(getattr(enterprise_policy, "enabled", False)),
        )
        result = await evaluate_contract_acceptance(
            contract=self.agent_contract,
            request=self.application_request,
            evaluator=self.acceptance_evaluator,
            final_response=text,
            history=self.history,
            workspace_root=self.tool_context.workspace_root,
            artifact_store=self.services.core.artifact_store,
            emit=self._emit,
            turn_id=self._current_turn_id,
            verification_ports=self.verification_ports,
            plan_control=self._turn_tool_context.plan_control,
            artifact_scope=artifact_scope,
        )
        if (
            result is not None
            and self.evidence_lifecycle_store is not None
            and self.acceptance_evidence_projection is not None
        ):
            self.acceptance_evidence_projection(
                self.evidence_lifecycle_store,
                task_id=(
                    attribution.task_id
                    or self.current_runtime_execution_id
                    or self.current_task_id
                ),
                result=result,
            )
        return result

    def usage_attribution(self) -> UsageAttribution:
        grant = self.tool_context.runtime.capability_grant
        metadata = getattr(grant, "metadata", {})
        principal = self.tool_context.principal
        workflow = self.current_task_workflow()
        return UsageAttribution(
            principal_id=str(
                getattr(principal, "subject", "") or
                getattr(principal, "principal_id", "") or
                "local"
            ),
            tenant_id=str(getattr(grant, "tenant_id", "") or ""),
            organization_id=str(
                getattr(principal, "organization_id", "")
                or (
                    metadata.get("organization_id", "")
                    if isinstance(metadata, Mapping) else ""
                )
            ),
            project_id=stable_project_id(
                self.tool_context.workspace_root,
                str(metadata.get("project_id", ""))
                if isinstance(metadata, Mapping) else "",
            ),
            workspace_id=str(self.tool_context.runtime.workspace_id or ""),
            agent_id=str(
                metadata.get("agent_id", "")
                if isinstance(metadata, Mapping) else ""
            ),
            workload_id=str(
                metadata.get("workload_id", "")
                if isinstance(metadata, Mapping) else ""
            ),
            task_id=str(getattr(grant, "task_id", "") or ""),
            task_type=(
                workflow.task_type.value if workflow is not None else ""
            ),
        )

