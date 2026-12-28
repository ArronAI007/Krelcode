"""Shared attempt lifecycle for raw and prepared LLM streams.

Host: mixed into ``LLMGateway``; uses its quotas, provider registry, health,
metrics, recovery policy and settlement helpers.
"""

# mypy: disable-error-code="attr-defined,has-type,override"

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator
from typing import Optional

from krelcode.contracts.gateway_reliability import GatewayRecoveryEventKind
from krelcode.core.errors import (
    LLMErrorKind,
    LLMRecoveryAction,
    LLMRecoveryDecision,
)
from krelcode.decision.llm.base import LLMEvent, LLMProvider, StreamFinished
from krelcode.decision.llm.error_policy import budget_exhausted as _budget_exhausted, classify_llm_error as _classify_llm_error
from krelcode.decision.llm.streaming import ContentAccumulator, LLMStreamTruncatedError, StreamDeadlineExceeded, StreamIdleTimeout, StreamTermination, StreamTimingEvent, StreamTimingPhase, controlled_stream
from .llm_errors import (
    LLMGatewayBudgetExhausted,
    LLMGatewayContextLengthError,
    LLMGatewayDenied,
    LLMGatewayError,
)
from .llm_stream_metrics import LLMGatewayStreamMetricsMixin
from .llm_stream_state import AttemptState, StreamExecution, StreamTotals
from .llm_support import is_first_token as _is_first_token, ttft_ms as _ttft_ms, with_idle_timeout as _with_idle_timeout


class LLMGatewayStreamMixin(LLMGatewayStreamMetricsMixin):
    @property
    def supports_prepared_requests(self) -> bool:
        return all(
            callable(getattr(provider, "prepare_request", None))
            for provider in self.providers.values()
        )

    async def _stream_candidates(
        self,
        execution: StreamExecution,
    ) -> AsyncIterator[LLMEvent]:
        request = execution.request
        context = request.context
        started_at = self._now()
        guarantee = self._enum_value(request.budget_guarantee)
        totals = StreamTotals(
            request=request,
            started_at=started_at,
            retention=self._empty_retention(),
            last_event_at=started_at,
            budget_guarantee=guarantee,
            budget_after=guarantee,
            max_billable_tokens=request.max_billable_tokens or 0,
            max_billable_cost_usd=request.max_billable_cost_usd or 0.0,
            observed_provider=execution.initial_provider,
            observed_model=execution.initial_model,
            request_reservation_id=execution.reservation_id,
        )
        try:
            candidates = tuple(execution.candidate_names())
            if not candidates:
                raise LLMGatewayDenied(
                    "没有满足 capability/health 的 LLM provider")
            budget = request.call_budget or self._call_budget(context)
            candidate_index = 0
            candidate_attempts: dict[str, int] = {}
            physical_attempt = 0
            while candidate_index < len(candidates):
                provider_name = candidates[candidate_index]
                provider = self.providers.get(provider_name)
                if provider is None:
                    candidate_index += 1
                    continue
                candidate_attempt = candidate_attempts.get(provider_name, 0)
                if candidate_attempt >= self._max_attempts_for(provider_name):
                    candidate_index += 1
                    continue
                budget = self._consume_attempt_budget(
                    budget, request, retry=physical_attempt > 0)
                candidate_attempts[provider_name] = candidate_attempt + 1
                index = physical_attempt
                physical_attempt += 1
                attempt_id = (
                    f"{budget.call_id}:attempt:{index}:"
                    f"{uuid.uuid4().hex[:8]}")
                totals.observed_provider = provider_name
                routing = self._attempt_routing(
                    execution.model_route,
                    provider_name,
                    provider,
                    fallback=candidate_index > 0,
                    retry=candidate_attempt > 0,
                )
                totals.observed_model = routing.candidate.model
                admitted = self._begin_attempt(
                    totals.request_reservation_id,
                    context,
                    request,
                    attempt_id=attempt_id,
                    attempt_index=index,
                    provider=provider_name,
                    model=totals.observed_model,
                )
                totals.attempt_ids.append(attempt_id)
                if not admitted.allowed:
                    classification = _budget_exhausted(
                        admitted.reason or "attempt 配额拒绝")
                    self._record_denied_attempt(
                        totals,
                        execution,
                        budget,
                        provider,
                        provider_name,
                        index,
                        attempt_id,
                        routing,
                        admitted,
                        classification,
                    )
                    raise LLMGatewayBudgetExhausted(classification)
                attempt = AttemptState(
                    provider_name=provider_name,
                    provider=provider,
                    index=index,
                    attempt_id=attempt_id,
                    routing=routing,
                    reservation_id=str(
                        admitted.metadata.get("reservation_id") or ""),
                    budget_guarantee=self._enum_value(
                        admitted.budget_guarantee),
                    max_billable_tokens=self._value_int(
                        admitted.metadata.get("max_billable_tokens")),
                    max_billable_cost_usd=self._value_float(
                        admitted.metadata.get("max_billable_cost_usd")),
                    price_version=str(
                        admitted.metadata.get("price_version", "") or ""),
                    call_id=budget.call_id,
                    attempts_remaining=budget.attempts_remaining,
                    cost_remaining_usd=budget.cost_remaining_usd,
                    deadline_at=budget.deadline_at,
                    started_at=self._now(),
                    retention=self._empty_retention(),
                    observed_retention=ContentAccumulator(
                        self.content_retention_policy),
                )
                attempt.budget_after = attempt.budget_guarantee
                (
                    attempt.cache_requested_mode,
                    attempt.cache_effective_mode,
                    attempt.cache_fallback,
                ) = self._cache_mode_fields(
                    provider, context, execution.prepared)
                totals.attempt_reservation_id = attempt.reservation_id
                try:
                    event_stream = self._open_controlled_stream(
                        execution,
                        provider_name,
                        provider,
                        budget,
                    )
                    async for event in self._consume_attempt_events(
                        event_stream, totals, attempt
                    ):
                        yield event
                    self._complete_attempt(totals, attempt)
                    self._settle_success_attempt(
                        execution, totals, attempt, candidate_index)
                    return
                except (GeneratorExit, asyncio.CancelledError):
                    self._cancel_attempt(request, totals, attempt)
                    raise
                except LLMGatewayBudgetExhausted as exc:
                    classification = exc.classification
                    attempt.outcome = "error"
                    attempt.error_type = type(exc).__name__
                    attempt.error_kind = self._enum_value(
                        classification.kind)
                    attempt.recovery_action = self._enum_value(
                        LLMRecoveryAction.FAIL)
                    attempt.execution_uncertain = False
                    attempt.recovery = LLMRecoveryDecision(
                        classification=classification,
                        action=LLMRecoveryAction.FAIL,
                        reason=classification.reason,
                    )
                    raise
                except Exception as exc:
                    recovery = self._handle_attempt_error(
                        execution,
                        totals,
                        attempt,
                        exc,
                        budget,
                        candidate_index,
                        candidate_attempts,
                        len(candidates),
                    )
                finally:
                    self._record_attempt_metrics(
                        execution, totals, attempt)
                if recovery is None or recovery.action is (
                    LLMRecoveryAction.FAIL
                ):
                    raise LLMGatewayError(
                        f"{execution.error_label} attempt ended without "
                        "a recovery decision")
                self._record_recovery(
                    kind=(
                        GatewayRecoveryEventKind.RETRY_SCHEDULED
                        if recovery.action is (
                            LLMRecoveryAction.RETRY_SAME_TARGET)
                        else GatewayRecoveryEventKind.FALLBACK_SELECTED
                    ),
                    context=context,
                    attempt_id=attempt.attempt_id,
                    provider=attempt.provider_name,
                    model=totals.observed_model,
                    classification=recovery.classification,
                    decision=recovery,
                    committed=attempt.emitted,
                    budget=budget,
                )
                if recovery.action is LLMRecoveryAction.RETRY_SAME_TARGET:
                    await self._wait_for_retry(recovery, budget)
                    continue
                totals.fallback_count += 1
                candidate_index += 1
            raise LLMGatewayError(
                f"{execution.error_label} attempt or candidate budget "
                "exhausted")
        except LLMGatewayBudgetExhausted as exc:
            totals.outcome = "error"
            totals.error_type = type(exc).__name__
            raise
        finally:
            self._record_stream_metrics(totals)

    def _open_controlled_stream(
        self,
        execution: StreamExecution,
        provider_name: str,
        provider: LLMProvider,
        budget: object,
    ) -> AsyncIterator[LLMEvent]:
        return _with_idle_timeout(
            controlled_stream(
                execution.open_stream(provider_name, provider),
                deadline_at=budget.deadline_at,
                sse_limits=self.sse_parse_limits,
                retention=self.content_retention_policy,
            ),
            self.stream_idle_timeout_seconds,
            deadline_at=budget.deadline_at,
        )

    async def _consume_attempt_events(
        self,
        event_stream: AsyncIterator[LLMEvent],
        totals: StreamTotals,
        attempt: AttemptState,
    ) -> AsyncIterator[LLMEvent]:
        assert attempt.observed_retention is not None
        async for event in event_stream:
            if isinstance(event, StreamTimingEvent):
                if event.phase is StreamTimingPhase.RESPONSE_HEADERS:
                    attempt.response_headers_at = event.at
                    attempt.provider_request_id = event.provider_request_id
                    attempt.upstream_http_status = event.http_status
                    if not totals.response_headers_at:
                        totals.response_headers_at = event.at
                elif event.phase is StreamTimingPhase.FIRST_BYTE:
                    attempt.first_byte_at = event.at
                    if not totals.first_byte_at:
                        totals.first_byte_at = event.at
                continue
            observed_at = self._now()
            gap_ms = max(
                0.0, (observed_at - totals.last_event_at) * 1000.0)
            attempt_gap_ms = max(
                0.0,
                (observed_at - (
                    attempt.started_at
                    if not attempt.first_event_at
                    else totals.last_event_at
                )) * 1000.0,
            )
            totals.max_idle_ms = max(totals.max_idle_ms, gap_ms)
            attempt.max_idle_ms = max(attempt.max_idle_ms, attempt_gap_ms)
            totals.last_event_at = observed_at
            if not totals.first_event_at:
                totals.first_event_at = observed_at
            if not totals.first_token_at and _is_first_token(event):
                totals.first_token_at = observed_at
            if not attempt.first_event_at:
                attempt.first_event_at = observed_at
            if not attempt.first_token_at and _is_first_token(event):
                attempt.first_token_at = observed_at
            if (
                not attempt.first_generation_at
                and _is_first_token(event)
            ):
                attempt.first_generation_at = observed_at
                if not totals.first_generation_at:
                    totals.first_generation_at = observed_at
            if hasattr(event, "text"):
                attempt.observed_retention.add_text(
                    str(getattr(event, "text") or ""))
            attempt.emitted = True
            totals.emitted_any = True
            if isinstance(event, StreamFinished):
                attempt.saw_finished = True
                attempt.result_digest = hashlib.sha256(
                    str(event.message.content or "").encode("utf-8")
                ).hexdigest()
                attempt.normal_finished_at = self._now()
                totals.normal_finished_at = attempt.normal_finished_at
                attempt.usage = dict(event.usage)
                attempt.termination = self._enum_value(event.termination)
                attempt.retention = (
                    event.retention
                    if (
                        event.retention.event_count > 0
                        or event.retention.content_bytes_seen > 0
                        or event.retention.audit_bytes_seen > 0
                    )
                    else attempt.observed_retention.stats()
                )
                totals.termination = attempt.termination
                totals.retention = attempt.retention
            yield event

    def _complete_attempt(
        self,
        totals: StreamTotals,
        attempt: AttemptState,
    ) -> None:
        attempt.outcome = "completed"
        if not attempt.normal_finished_at:
            attempt.normal_finished_at = self._now()
            totals.normal_finished_at = attempt.normal_finished_at
        if not attempt.termination:
            attempt.termination = StreamTermination.COMPLETED.value
            totals.termination = attempt.termination
        attempt.input_tokens = int(attempt.usage.get(
            "input_tokens", totals.request.estimated_input_tokens))
        attempt.output_tokens = int(attempt.usage.get("output_tokens", 0))
        attempt.usage_source = self._usage_source(
            attempt.usage,
            finished=attempt.saw_finished,
            estimated=attempt.saw_finished,
        )
        attempt.settlement_status = self._settle_attempt(
            attempt.reservation_id,
            tokens=self._billable_tokens(attempt.usage),
            cost_usd=self._attempt_actual_cost(
                attempt.reservation_id,
                attempt.usage,
                totals.request.estimated_cost_usd,
            ),
            usage_known=attempt.usage_source == "provider",
            price_version=self._attempt_price_version(
                attempt.reservation_id),
        )
        totals.usage = attempt.usage
        totals.usage_source = attempt.usage_source
        totals.outcome = "completed"

    def _cancel_attempt(
        self,
        request: object,
        totals: StreamTotals,
        attempt: AttemptState,
    ) -> None:
        attempt.outcome = "cancelled"
        attempt.error_type = "Cancelled"
        attempt.termination = StreamTermination.CANCELLED.value
        totals.termination = attempt.termination
        attempt.execution_uncertain = True
        attempt.usage_source = "estimated"
        attempt.input_tokens = request.estimated_input_tokens
        attempt.output_tokens = 0
        attempt.actual_cost_usd = request.estimated_cost_usd
        assert attempt.observed_retention is not None
        attempt.retention = attempt.observed_retention.stats()
        totals.retention = attempt.retention
        attempt.settlement_status = self._settle_attempt(
            attempt.reservation_id,
            tokens=attempt.input_tokens + request.estimated_output_tokens,
            cost_usd=request.estimated_cost_usd,
            usage_known=False,
            price_version=self._attempt_price_version(
                attempt.reservation_id),
        )

    def _settle_success_attempt(
        self,
        execution: StreamExecution,
        totals: StreamTotals,
        attempt: AttemptState,
        candidate_index: int,
    ) -> None:
        attempt.actual_cost_usd = self._attempt_actual_cost(
            attempt.reservation_id,
            attempt.usage,
            totals.request.estimated_cost_usd,
        )
        finished_at = self._now()
        if self.health is not None:
            self.health.record_success(
                attempt.provider_name,
                latency_ms=(finished_at - attempt.started_at) * 1000.0,
            )
        metadata: dict[str, object] = {
            "execution_status": "succeeded",
            "result_digest": attempt.result_digest,
            "request_reservation_id": totals.request_reservation_id,
            "reservation_id": attempt.reservation_id,
            "provider": attempt.provider_name,
            "model": totals.observed_model,
            "attempt_id": attempt.attempt_id,
            "attempt_index": attempt.index,
            "usage_source": attempt.usage_source,
            "fallback_index": candidate_index,
            "duration_ms": int((finished_at - attempt.started_at) * 1000),
            "input_tokens": attempt.input_tokens,
            "output_tokens": attempt.output_tokens,
            "ttft_ms": _ttft_ms(
                attempt.started_at, attempt.first_token_at),
            "max_stream_idle_ms": round(attempt.max_idle_ms, 3),
        }
        if execution.prepared is not None:
            metadata["prepared_digest"] = execution.prepared.payload_digest
        self._audit_after_execution(
            totals.context,
            "llm.complete",
            execution.audit_decision,
            metadata,
        )

    def _handle_attempt_error(
        self,
        execution: StreamExecution,
        totals: StreamTotals,
        attempt: AttemptState,
        exc: Exception,
        budget: object,
        candidate_index: int,
        candidate_attempts: dict[str, int],
        candidate_count: int,
    ) -> Optional[LLMRecoveryDecision]:
        classification = _classify_llm_error(
            exc, committed=attempt.emitted)
        if isinstance(exc, StreamIdleTimeout):
            attempt.termination = StreamTermination.IDLE_TIMEOUT.value
        elif isinstance(exc, StreamDeadlineExceeded):
            attempt.termination = StreamTermination.DEADLINE_EXCEEDED.value
        elif isinstance(exc, LLMStreamTruncatedError):
            attempt.termination = (
                StreamTermination.TRANSPORT_EOF_WITHOUT_TERMINAL.value)
        assert attempt.observed_retention is not None
        attempt.retention = attempt.observed_retention.stats()
        totals.retention = attempt.retention
        totals.termination = attempt.termination
        attempt.error_kind = self._enum_value(classification.kind)
        attempt.outcome = "error"
        attempt.error_type = type(exc).__name__
        attempt.input_tokens = int(
            attempt.usage.get("input_tokens", 0))
        attempt.output_tokens = int(
            attempt.usage.get("output_tokens", 0))
        attempt.usage_source = self._usage_source(
            attempt.usage,
            finished=attempt.saw_finished,
            estimated=False,
        )
        attempt.settlement_status = self._settle_attempt(
            attempt.reservation_id,
            tokens=(
                self._billable_tokens(attempt.usage)
                if attempt.emitted else 0),
            cost_usd=self._attempt_actual_cost(
                attempt.reservation_id,
                attempt.usage,
                (
                    totals.request.estimated_cost_usd
                    if attempt.emitted else 0.0
                ),
            ),
            usage_known=False,
            price_version=self._attempt_price_version(
                attempt.reservation_id),
        )
        totals.usage = attempt.usage
        totals.usage_source = attempt.usage_source
        self._record_health_failure(
            context=totals.context,
            attempt_id=attempt.attempt_id,
            provider=attempt.provider_name,
            model=totals.observed_model,
            classification=classification,
            budget=budget,
            error=exc,
        )
        recovery: LLMRecoveryDecision = self._recovery_decision(
            classification,
            committed=attempt.emitted,
            has_fallback=candidate_index + 1 < candidate_count,
            target_retry_possible=(
                candidate_attempts[attempt.provider_name]
                < self._max_attempts_for(attempt.provider_name)
                and (
                    self.health is None
                    or self.health.is_available(attempt.provider_name)
                )
            ),
            budget=budget,
            request=totals.request,
            target_attempt=candidate_attempts[attempt.provider_name],
            provider_name=attempt.provider_name,
        )
        if recovery.classification.kind is not classification.kind:
            attempt.error_kind = self._enum_value(
                recovery.classification.kind)
        attempt.recovery_action = self._enum_value(recovery.action)
        attempt.execution_uncertain = self._execution_uncertain(
            classification, committed=attempt.emitted)
        attempt.recovery = recovery
        if recovery.action in (
            LLMRecoveryAction.FAIL,
            LLMRecoveryAction.COMPACT_CONTEXT,
        ):
            totals.outcome = "error"
            totals.error_type = type(exc).__name__
            self._record_recovery(
                kind=GatewayRecoveryEventKind.TERMINAL_FAILURE,
                context=totals.context,
                attempt_id=attempt.attempt_id,
                provider=attempt.provider_name,
                model=totals.observed_model,
                classification=recovery.classification,
                decision=recovery,
                committed=attempt.emitted,
                budget=budget,
            )
            self._audit_after_execution(
                totals.context,
                "llm.error",
                execution.audit_decision,
                {
                    "execution_status": (
                        "unknown"
                        if attempt.execution_uncertain else "failed"
                    ),
                    "result_digest": attempt.result_digest,
                    "request_reservation_id": (
                        totals.request_reservation_id),
                    "reservation_id": attempt.reservation_id,
                    "provider": attempt.provider_name,
                    "model": totals.observed_model,
                    "attempt_id": attempt.attempt_id,
                    "error_type": type(exc).__name__,
                    "error_kind": self._enum_value(
                        recovery.classification.kind),
                    "emitted_before_error": attempt.emitted,
                    "execution_uncertain": attempt.execution_uncertain,
                    "ttft_ms": _ttft_ms(
                        attempt.started_at, attempt.first_token_at),
                    "max_stream_idle_ms": round(attempt.max_idle_ms, 3),
                },
            )
            if recovery.classification.kind is LLMErrorKind.BUDGET_EXHAUSTED:
                attempt.error_type = "LLMGatewayBudgetExhausted"
                raise LLMGatewayBudgetExhausted(
                    recovery.classification) from exc
            if recovery.classification.kind is LLMErrorKind.CONTEXT_LENGTH:
                raise LLMGatewayContextLengthError(
                    recovery.classification) from exc
            raise
        return recovery





__all__ = ["LLMGatewayStreamMixin"]
