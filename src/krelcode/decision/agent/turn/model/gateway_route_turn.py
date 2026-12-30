"""Gateway route observation and per-step routing context for a turn."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Mapping, cast

from krelcode.contracts.application import TaskBudget
from krelcode.contracts.degradation import model_degradation_threshold
from krelcode.contracts.gateway_request import GatewayContext
from krelcode.core.events import ModelRouteSelected


class GatewayRouteTurnMixin:
    """Apply the gateway route decision to the provider call context."""

    def _observe_gateway_model_route(self, route: object) -> None:
        if not hasattr(route, "to_dict"):
            return
        route_mapping = cast(Mapping[str, object], route.to_dict())
        step_id = str(route_mapping.get("step_id") or "")
        decision_id = str(
            route_mapping.get("route_decision_id") or "")
        route_key = f"{step_id}\0{decision_id}"
        if route_key == self._last_gateway_route_decision_id:
            return
        self._last_gateway_route_decision_id = route_key
        selected = ModelRouteSelected(model_route=route_mapping)
        for outcome in self.routing_tracker.observe(selected):
            self._record_step_routing_outcome(outcome)

    def _handle_gateway_model_route(self, route: object) -> None:
        self._observe_gateway_model_route(route)
        try:
            task = asyncio.create_task(
                self._notify_routing_state_changed())
        except RuntimeError:
            return
        self._routing_persist_scheduled = True
        self._routing_persistence_tasks.add(task)
        task.add_done_callback(
            self._routing_persistence_tasks.discard)

    async def _flush_routing_persistence(self) -> None:
        if self._routing_persistence_tasks:
            pending = tuple(self._routing_persistence_tasks)
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        if self._routing_persist_scheduled:
            self._routing_persist_scheduled = False
            return
        await self._notify_routing_state_changed()

    def _apply_model_routing_context(self, step: int) -> None:
        set_context = getattr(self.dependencies.llm, "set_context", None)
        if not callable(set_context):
            return
        set_route_callback = getattr(
            self.dependencies.llm,
            "set_model_route_callback",
            None,
        )
        if callable(set_route_callback):
            set_route_callback(self._handle_gateway_model_route)
        attribution = self.usage_attribution()
        existing = getattr(self.dependencies.llm, "context", None)
        metadata = (
            dict(existing.metadata)
            if isinstance(existing, GatewayContext) else {}
        )
        signals = self.routing_tracker.signals(step)
        state = getattr(self, "runtime_state", None)
        turn_state = getattr(state, "turn", None)
        app_metadata = (
            getattr(self.application_request, "metadata", {})
            if self.application_request is not None else {}
        )
        priority = str(
            (app_metadata.get("priority")
             if isinstance(app_metadata, Mapping) else "")
            or getattr(turn_state, "current_priority", "normal")
            or "normal"
        ).strip().lower()
        scheduling_class = str(
            (app_metadata.get("scheduling_class")
             if isinstance(app_metadata, Mapping) else "")
            or getattr(turn_state, "current_scheduling_class", "normal")
            or "normal"
        ).strip().lower()
        threshold = model_degradation_threshold(priority, scheduling_class)
        ledger = getattr(self, "budget_ledger", None)
        should_degrade = getattr(ledger, "should_degrade_model", None)
        if callable(should_degrade) and bool(should_degrade(threshold)):
            signals = replace(signals, budget_pressure=True)
            ratio_getter = getattr(ledger, "token_budget_ratio", None)
            ratio = ratio_getter() if callable(ratio_getter) else None
            metadata.update({
                "economy_enabled": True,
                "route_switch_reason": (
                    "low_priority_token_budget_degradation"
                    if threshold < 0.70
                    else "token_budget_over_70_percent"
                ),
                "token_budget_ratio": round(float(ratio or 0.0), 4),
                "degradation_threshold": threshold,
                "priority": priority,
                "scheduling_class": scheduling_class,
            })
        if bool(getattr(self, "_resource_pressure_active", False)):
            signals = replace(signals, budget_pressure=True)
            metadata.update({
                "economy_enabled": True,
                "route_switch_reason": "resource_pressure_model_fallback",
                "resource_pressure": True,
            })
        step_id = signals.step_id
        call_id = self.current_call_id or f"{self._current_turn_id}:{step_id}"
        business_idempotency_key = str(
            getattr(turn_state, "current_idempotency_key", "") or "")
        metadata.update({
            "step_routing_signals": signals.to_dict(),
            "step_id": step_id,
            "call_id": call_id,
            "idempotency_key": business_idempotency_key,
            "context_cache_epoch": self.routing_tracker.cache_epoch,
            "routing_task_family": self.routing_tracker.task_family,
            "priority": priority,
            "scheduling_class": scheduling_class,
        })
        if callable(getattr(ledger, "retry_tokens_remaining", None)):
            metadata["retry_token_budget"] = ledger
        trace = self.observability_trace_context
        set_context(GatewayContext(
            request_id=f"{self._current_turn_id}:{step_id}",
            principal_id=attribution.principal_id or "local",
            priority=priority,
            scheduling_class=scheduling_class,
            budget=(
                existing.budget
                if isinstance(existing, GatewayContext) else (
                    self.application_request.budget
                    if self.application_request is not None else None
                )
            ) or TaskBudget(),
            metadata=metadata,
            session_id=str(
                self._turn_tool_context.runtime.session_id or ""),
            turn_id=self._current_turn_id,
            step_id=step_id,
            task_id=attribution.task_id,
            execution_id=attribution.runtime_execution_id,
            workspace_id=attribution.workspace_id,
            agent_id=attribution.agent_id,
            project_id=attribution.project_id,
            idempotency_key=business_idempotency_key,
            trace_id=str(getattr(trace, "trace_id", "") or ""),
            traceparent=str(getattr(trace, "traceparent", "") or ""),
            trace_state=dict(
                getattr(trace, "trace_state", {}) or {}),
            verified_principal=(
                existing.verified_principal
                if isinstance(existing, GatewayContext) else None
            ),
        ))

