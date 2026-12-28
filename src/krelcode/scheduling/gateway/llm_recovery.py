"""Retry, recovery and provider-health decisions for the LLM gateway."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

from krelcode.contracts.gateway_reliability import GatewayRecoveryEventKind, LLMCallBudget
from krelcode.core.errors import (
    LLMErrorClassification,
    LLMErrorKind,
    LLMRecoveryAction,
    LLMRecoveryDecision,
)
from krelcode.contracts.gateway_decision import GatewayDecision, GatewayLayer
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.gateway_request import GatewayContext, LLMGatewayRequest
from krelcode.contracts.gateway_reliability import GatewayRecoveryEvent
from krelcode.decision.llm.error_policy import budget_exhausted as _budget_exhausted
from krelcode.decision.llm.retry import retry_after_jittered_delay
from krelcode.decision.llm.streaming import StreamRetentionStats
from .llm_errors import LLMGatewayBudgetExhausted


class LLMGatewayRecoveryMixin:
        def _recovery_decision(
            self,
            classification: LLMErrorClassification,
            *,
            committed: bool,
            has_fallback: bool,
            target_retry_possible: bool,
            budget: LLMCallBudget,
            request: LLMGatewayRequest,
            target_attempt: int,
            provider_name: str = "",
        ) -> LLMRecoveryDecision:
            if classification.requires_context_compression:
                return LLMRecoveryDecision(
                    classification=classification,
                    action=LLMRecoveryAction.COMPACT_CONTEXT,
                    reason=(
                        "context overflow must be handled by the harness"),
                )
            if (
                committed
                or classification.terminal
                or classification.kind is LLMErrorKind.BUDGET_EXHAUSTED
                or not budget.retry_permitted
            ):
                return LLMRecoveryDecision(
                    classification=classification,
                    action=LLMRecoveryAction.FAIL,
                    reason=(
                        "response committed"
                        if committed else classification.reason
                    ),
                )
            budget_problem = self._attempt_budget_problem(
                budget, request, retry=True)
            if (
                budget_problem is not None
                and (classification.retryable or classification.fallback_allowed)
            ):
                return LLMRecoveryDecision(
                    classification=budget_problem,
                    action=LLMRecoveryAction.FAIL,
                    reason=budget_problem.reason,
                )
            fallback_ready = (
                has_fallback
                and classification.fallback_allowed
                and budget_problem is None
            )
            if (
                classification.retryable
                and target_retry_possible
                and budget_problem is None
            ):
                delay_cap = min(
                    self.retry_base_delay_seconds
                    * (2.0 ** max(0, target_attempt - 1)),
                    self.retry_max_delay_seconds,
                )
                retry_after = classification.retry_after_seconds
                if (
                    retry_after is not None
                    and retry_after > self.max_retry_after_seconds
                ):
                    if fallback_ready:
                        return LLMRecoveryDecision(
                            classification=classification,
                            action=LLMRecoveryAction.FALLBACK_TARGET,
                            reason="retry-after exceeds configured maximum",
                        )
                    return LLMRecoveryDecision(
                        classification=classification,
                        action=LLMRecoveryAction.FAIL,
                        reason="retry-after exceeds configured maximum",
                    )
                delay = retry_after_jittered_delay(
                    delay_cap, retry_after, self._jitter())
                delay = self._schedule_provider_retry(
                    provider_name, delay)
                if (
                    budget.deadline_at is not None
                    and self._now() + delay >= budget.deadline_at
                ):
                    if fallback_ready:
                        return LLMRecoveryDecision(
                            classification=classification,
                            action=LLMRecoveryAction.FALLBACK_TARGET,
                            reason="retry delay exceeds call deadline",
                        )
                    return LLMRecoveryDecision(
                        classification=classification,
                        action=LLMRecoveryAction.FAIL,
                        reason="retry delay exceeds call deadline",
                    )
                return LLMRecoveryDecision(
                    classification=classification,
                    action=LLMRecoveryAction.RETRY_SAME_TARGET,
                    delay_seconds=delay,
                    reason="transient error before response commit",
                )
            if fallback_ready:
                return LLMRecoveryDecision(
                    classification=classification,
                    action=LLMRecoveryAction.FALLBACK_TARGET,
                    reason="target recovery unavailable; trying compatible model",
                )
            return LLMRecoveryDecision(
                classification=classification,
                action=LLMRecoveryAction.FAIL,
                reason="no compatible recovery path within call budget",
            )


        def _record_recovery(
            self,
            *,
            kind: GatewayRecoveryEventKind,
            context: GatewayContext,
            attempt_id: str,
            provider: str,
            model: str,
            classification: LLMErrorClassification,
            decision: LLMRecoveryDecision,
            committed: bool,
            budget: LLMCallBudget,
        ) -> None:
            event = GatewayRecoveryEvent(
                kind=kind,
                call_id=budget.call_id,
                attempt_id=attempt_id,
                provider=provider,
                model=model,
                occurred_at=self._now(),
                error_kind=classification.kind,
                action=decision.action,
                committed=committed,
                execution_uncertain=self._execution_uncertain(
                    classification, committed=committed),
                attempts_remaining=budget.attempts_remaining,
                cost_remaining_usd=budget.cost_remaining_usd,
                deadline_at=budget.deadline_at,
                delay_seconds=decision.delay_seconds,
                reason=decision.reason,
            )
            recorder = getattr(self.metrics, "record_recovery", None)
            if callable(recorder):
                recorder(event)
            self._audit(
                context,
                f"llm.{self._enum_value(event.kind)}",
                GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=kind is not GatewayRecoveryEventKind.TERMINAL_FAILURE,
                    reason=decision.reason,
                    route=f"{provider}/{model}",
                ),
                event.to_dict(),
            )


        def _record_health_failure(
            self,
            *,
            context: GatewayContext,
            attempt_id: str,
            provider: str,
            model: str,
            classification: LLMErrorClassification,
            budget: LLMCallBudget,
            error: BaseException,
        ) -> None:
            if self.health is None or not (
                classification.kind in (
                    LLMErrorKind.RATE_LIMITED,
                    LLMErrorKind.SERVER_TRANSIENT,
                    LLMErrorKind.NETWORK_UNKNOWN,
                )
            ):
                return
            was_available = self.health.is_available(provider)
            if not was_available:
                return
            self.health.record_failure(provider, error)
            if was_available and not self.health.is_available(provider):
                event = GatewayRecoveryEvent(
                    kind=GatewayRecoveryEventKind.HEALTH_REMOVED,
                    call_id=budget.call_id,
                    attempt_id=attempt_id,
                    provider=provider,
                    model=model,
                    occurred_at=self._now(),
                    error_kind=classification.kind,
                    execution_uncertain=self._execution_uncertain(
                        classification, committed=False),
                    attempts_remaining=budget.attempts_remaining,
                    cost_remaining_usd=budget.cost_remaining_usd,
                    deadline_at=budget.deadline_at,
                    reason="provider failure threshold reached",
                )
                recorder = getattr(self.metrics, "record_recovery", None)
                if callable(recorder):
                    recorder(event)
                self._audit(
                    context,
                    "llm.health_removed",
                    GatewayDecision(
                        layer=GatewayLayer.LLM,
                        allowed=True,
                        reason=event.reason,
                        route=f"{provider}/{model}",
                    ),
                    event.to_dict(),
                )


        def _schedule_provider_retry(
            self,
            provider_name: str,
            delay_seconds: float,
        ) -> float:
            """Coordinate retry starts across agents sharing a limiter."""
            name = str(provider_name or "").strip()
            if not name:
                return delay_seconds
            quota = getattr(self, "quota", None)
            limiter = getattr(quota, "adaptive_limiter", None)
            if limiter is None:
                limiter = getattr(
                    getattr(self, "health", None), "adaptive_limiter", None)
            reserve = getattr(limiter, "reserve_retry_delay", None)
            if callable(reserve):
                return float(reserve(
                    name, delay_seconds, now=self._now()))
            return delay_seconds


        async def _wait_for_retry(
            self,
            decision: LLMRecoveryDecision,
            budget: LLMCallBudget,
        ) -> None:
            if decision.delay_seconds <= 0:
                return
            await self._sleep(decision.delay_seconds)
            if (
                budget.deadline_at is not None
                and self._now() >= budget.deadline_at
            ):
                raise LLMGatewayBudgetExhausted(
                    _budget_exhausted("LLM call deadline exhausted during retry"))


        @staticmethod
        def _execution_uncertain(
            classification: LLMErrorClassification,
            *,
            committed: bool,
        ) -> bool:
            if committed:
                return False
            return classification.kind in (
                LLMErrorKind.PROTOCOL_ERROR,
                LLMErrorKind.SERVER_TRANSIENT,
                LLMErrorKind.NETWORK_UNKNOWN,
            )


        def _record_attempt(self, metrics: GatewayAttemptMetrics) -> None:
            record = getattr(self.metrics, "record_attempt", None)
            if callable(record):
                record(metrics)


        def _empty_retention(self) -> StreamRetentionStats:
            return StreamRetentionStats(
                mode=self._enum_value(self.content_retention_policy.mode),
                content_bytes_seen=0,
                retained_content_bytes=0,
                audit_bytes_seen=0,
                retained_audit_bytes=0,
                peak_buffer_bytes=0,
                event_count=0,
            )


        def _now(self) -> float:
            value = self._clock()
            return float(value)
