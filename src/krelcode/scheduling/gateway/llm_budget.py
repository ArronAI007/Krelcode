"""Budget, billing, reservation and settlement for the LLM gateway."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

from collections.abc import Mapping
from typing import Optional
from krelcode.contracts.budget import BillingEstimate, BudgetGuarantee, BudgetReconciliationRecord, BudgetScopeKind, BudgetScopeRef, PriceVersion
from krelcode.contracts.gateway_decision import (
    GatewayDependencyMode,
    QuotaReservationDenied,
    QuotaReservationStatus,
)
from krelcode.contracts.gateway_reliability import GatewayRecoveryEventKind, LLMCallBudget
from krelcode.core.errors import LLMErrorClassification
from krelcode.contracts.gateway_decision import GatewayDecision, GatewayLayer, QuotaReservation
from krelcode.contracts.gateway_request import GatewayContext, LLMGatewayRequest
from krelcode.contracts.gateway_reliability import GatewayRecoveryEvent
from krelcode.decision.llm.base import supports_keyword_argument
from krelcode.decision.llm.error_policy import budget_exhausted as _budget_exhausted
from .llm_support import settle_quota as _settle_quota
from .llm_errors import LLMGatewayBudgetExhausted, LLMGatewayError
from .quota import normalize_quota_decision


from .llm_pricing import _catalog_price_version, _cost_for_usage


class LLMGatewayBudgetMixin:
        def _call_budget(self, context: GatewayContext) -> LLMCallBudget:
            if context.call_budget is not None:
                return context.call_budget
            metadata = context.metadata
            deadline = metadata.get("deadline_at")
            if deadline is None:
                timeout = metadata.get("request_timeout_seconds")
                if timeout is None:
                    timeout = self.request_timeout_seconds
                if timeout is not None:
                    deadline = self._now() + max(0.0, float(str(timeout)))
            attempts = metadata.get(
                "attempts_remaining", self.max_total_attempts)
            cost = metadata.get("cost_remaining_usd")
            retry_tokens = self._retry_tokens_initial(context)
            return LLMCallBudget(
                call_id=str(
                    metadata.get("call_id") or context.request_id),
                deadline_at=(
                    float(str(deadline)) if deadline is not None else None),
                attempts_remaining=min(
                    self.max_total_attempts,
                    max(0, int(str(attempts))),
                ),
                cost_remaining_usd=(
                    max(0.0, float(str(cost)))
                    if cost is not None else None
                ),
                retry_permitted=bool(
                    metadata.get("retry_permitted", True)),
                retry_tokens_remaining=retry_tokens,
            )


        def _reserve(
            self,
            context: GatewayContext,
            request: LLMGatewayRequest,
        ) -> GatewayDecision:
            if self.quota is None:
                if self.dependency_mode is GatewayDependencyMode.STRICT:
                    return GatewayDecision(
                        layer=GatewayLayer.LLM,
                        allowed=False,
                        reason=(
                            "strict gateway dependency unavailable: quota"),
                        route="quota:unavailable",
                    )
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=True,
                    route="quota:disabled",
                )
            reserve = getattr(self.quota, "reserve", None)
            if not callable(reserve):
                if self.dependency_mode is GatewayDependencyMode.STRICT:
                    return GatewayDecision(
                        layer=GatewayLayer.LLM,
                        allowed=False,
                        reason=(
                            "strict gateway dependency unavailable: quota"),
                        route="quota:unavailable",
                    )
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=True,
                    route="quota:unavailable",
                )
            try:
                decision = reserve(
                    context.tenant_id,
                    tokens=(
                        request.estimated_input_tokens
                        + request.estimated_output_tokens
                    ),
                    cost_usd=request.estimated_cost_usd,
                    layer=GatewayLayer.LLM,
                    task_id=context.task_id,
                    max_billable_tokens=request.max_billable_tokens,
                    max_billable_cost_usd=request.max_billable_cost_usd,
                    guarantee=request.budget_guarantee,
                    price_version=(
                        request.billing_estimate.price_version
                        if request.billing_estimate is not None else None
                    ),
                    attribution=context.usage_attribution(),
                    priority=context.priority,
                    scheduling_class=context.scheduling_class,
                )
            except TypeError:
                decision = reserve(
                    context.tenant_id,
                    tokens=(
                        request.estimated_input_tokens
                        + request.estimated_output_tokens
                    ),
                    cost_usd=request.estimated_cost_usd,
                    task_id=context.task_id,
                )
            return normalize_quota_decision(decision, GatewayLayer.LLM)


        def _reserve_request(
            self,
            context: GatewayContext,
            request: LLMGatewayRequest,
            *,
            provider: str = "",
        ) -> GatewayDecision:
            begin_request = getattr(self.quota, "begin_request", None)
            if self.quota is None or not callable(begin_request):
                if request.budget_guarantee is BudgetGuarantee.STRICT_BUDGET:
                    return GatewayDecision(
                        layer=GatewayLayer.LLM,
                        allowed=False,
                        reason=(
                            "strict budget requires hierarchical quota "
                            "begin_request"
                        ),
                        route="quota:request",
                        budget_guarantee=request.budget_guarantee,
                    )
                return self._reserve(context, request)
            try:
                kwargs: dict[str, object] = {
                    "request_id": context.request_id,
                    "task_id": context.task_id,
                    "estimated_tokens": (
                        request.estimated_input_tokens
                        + request.estimated_output_tokens
                    ),
                    "estimated_cost_usd": request.estimated_cost_usd,
                    "max_billable_tokens": request.max_billable_tokens,
                    "max_billable_cost_usd": request.max_billable_cost_usd,
                    "guarantee": request.budget_guarantee,
                    "scopes": request.budget_scopes,
                    "price_version": (
                        request.billing_estimate.price_version
                        if request.billing_estimate is not None else None
                    ),
                    "attribution": context.usage_attribution(),
                }
                if supports_keyword_argument(begin_request, "provider"):
                    kwargs["provider"] = provider
                if supports_keyword_argument(begin_request, "priority"):
                    kwargs["priority"] = context.priority
                    kwargs["scheduling_class"] = context.scheduling_class
                reservation = begin_request(
                    context.tenant_id,
                    **kwargs,
                )
            except QuotaReservationDenied as exc:
                return normalize_quota_decision(
                    exc.decision, GatewayLayer.LLM)
            except Exception as exc:
                if self.dependency_mode is GatewayDependencyMode.STRICT:
                    return GatewayDecision(
                        layer=GatewayLayer.LLM,
                        allowed=False,
                        reason=(
                            "strict gateway quota request failed: "
                            f"{type(exc).__name__}"
                        ),
                        route="quota:request",
                    )
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=True,
                    route="quota:unavailable",
                )
            if not isinstance(reservation, QuotaReservation):
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason="quota begin_request 返回非法 reservation",
                    route="quota:request",
                )
            return GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=True,
                route=f"quota:request:{reservation.reservation_id}",
                quota_remaining=max(
                    0,
                    reservation.estimated_tokens - reservation.actual_tokens,
                ),
                metadata={
                    "reservation_id": reservation.reservation_id,
                    "scope": str(getattr(
                        reservation.scope, "value", reservation.scope)),
                    "budget_guarantee": self._enum_value(
                        reservation.guarantee),
                    "max_billable_tokens": reservation.max_billable_tokens,
                    "max_billable_cost_usd": (
                        reservation.max_billable_cost_usd),
                },
                budget_guarantee=reservation.guarantee,
            )


        def _settle_request(
            self,
            context: GatewayContext,
            request: LLMGatewayRequest,
            reservation_id: str,
            *,
            tokens: int,
            usage: Optional[Mapping[str, int]] = None,
            usage_known: bool,
        ) -> None:
            if not reservation_id or self.quota is None:
                return
            settle_request = getattr(self.quota, "settle_request", None)
            try:
                if callable(settle_request):
                    price = (
                        request.billing_estimate.price_version
                        if request.billing_estimate is not None else None
                    )
                    actual_cost = request.estimated_cost_usd
                    if price is not None and usage:
                        actual_cost = _cost_for_usage(price, usage)
                    kwargs: dict[str, object] = {
                        "tokens": max(0, int(tokens)),
                        "cost_usd": max(0.0, actual_cost),
                        "usage_known": usage_known,
                    }
                    if supports_keyword_argument(
                        settle_request, "price_version"
                    ):
                        kwargs["price_version"] = price
                    settle_request(reservation_id, **kwargs)
                    return
                _settle_quota(
                    self.quota,
                    context.tenant_id,
                    reservation_id,
                    tokens=max(0, int(tokens)),
                    cost_usd=request.estimated_cost_usd,
                    usage_known=usage_known,
                )
            except Exception:
                if self.dependency_mode is GatewayDependencyMode.STRICT:
                    raise


        def _settle_attempt(
            self,
            reservation_id: str,
            *,
            tokens: int,
            cost_usd: float,
            usage_known: bool,
            price_version: Optional[PriceVersion] = None,
        ) -> str:
            if not reservation_id or self.quota is None:
                return "unreserved"
            settle_attempt = getattr(self.quota, "settle_attempt", None)
            if not callable(settle_attempt):
                return "request_only"
            try:
                kwargs: dict[str, object] = {
                    "tokens": max(0, int(tokens)),
                    "cost_usd": max(0.0, float(cost_usd)),
                    "usage_known": usage_known,
                }
                if supports_keyword_argument(settle_attempt, "price_version"):
                    kwargs["price_version"] = price_version
                reservation = settle_attempt(reservation_id, **kwargs)
            except Exception:
                return "settlement_error"
            status = getattr(
                reservation, "status", QuotaReservationStatus.UNKNOWN_HOLD)
            return str(getattr(status, "value", status) or "unknown")


        def _record_budget_event(
            self,
            *,
            kind: GatewayRecoveryEventKind,
            context: GatewayContext,
            attempt_id: str,
            provider: str,
            model: str,
            reservation: QuotaReservation,
            committed: bool,
        ) -> None:
            event = GatewayRecoveryEvent(
                kind=kind,
                call_id=(
                    context.call_budget.call_id
                    if context.call_budget is not None
                    else context.request_id
                ),
                attempt_id=attempt_id,
                provider=provider,
                model=model,
                occurred_at=self._now(),
                committed=committed,
                execution_uncertain=reservation.unknown_hold,
                reason=(
                    "unknown usage hold retained"
                    if kind is GatewayRecoveryEventKind.UNKNOWN_HOLD_RETAINED
                    else "actual usage exceeded authorized reservation"
                ),
                metadata={
                    "reservation_id": reservation.reservation_id,
                    "budget_guarantee": self._enum_value(
                        reservation.guarantee),
                    "budget_guarantee_after": self._enum_value(
                        reservation.guarantee_after),
                    "overage_tokens": reservation.overage_tokens,
                    "overage_cost_usd": reservation.overage_cost_usd,
                    "price_version": (
                        reservation.price_version.version
                        if reservation.price_version is not None else ""
                    ),
                },
            )
            recorder = getattr(self.metrics, "record_recovery", None)
            if callable(recorder):
                recorder(event)
            self._audit(
                context,
                f"llm.{self._enum_value(event.kind)}",
                GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=True,
                    reason=event.reason,
                    route=f"{provider}/{model}",
                    budget_guarantee=reservation.guarantee_after,
                ),
                event.to_dict(),
            )


        def _billing_estimate(
            self,
            context: GatewayContext,
            *,
            model: str,
            input_tokens: int,
            output_tokens: int,
        ) -> Optional[BillingEstimate]:
            normalized_input = max(0, int(input_tokens))
            normalized_output = max(0, int(output_tokens))
            if normalized_output <= 0:
                return None
            cache_read = self._metadata_int(
                context, "cache_read_tokens")
            cache_creation = self._metadata_int(
                context, "cache_creation_tokens")
            max_tokens = (
                normalized_input
                + normalized_output
                + cache_read
                + cache_creation
            )
            raw_cost = context.metadata.get("max_billable_cost_usd")
            if raw_cost is None:
                raw_cost = context.metadata.get("estimated_cost_usd")
            price = self._price_for_model(context, model)
            derived_cost = 0.0
            if price is not None:
                derived_cost = (
                    normalized_input * price.input_per_million
                    + normalized_output * price.output_per_million
                    + cache_read * price.input_per_million
                    * price.cache_read_factor
                    + cache_creation * price.input_per_million
                    * price.cache_creation_factor
                ) / 1_000_000
            try:
                max_cost = max(
                    derived_cost,
                    max(0.0, float(str(raw_cost or 0.0))),
                )
            except (TypeError, ValueError):
                max_cost = derived_cost
            declared_tokens = self._metadata_int(
                context, "max_billable_tokens")
            max_tokens = max(max_tokens, declared_tokens)
            return BillingEstimate(
                max_billable_tokens=max_tokens,
                max_billable_cost_usd=max_cost,
                price_version=price,
                input_tokens=normalized_input,
                max_output_tokens=normalized_output,
                cache_read_tokens=cache_read,
                cache_creation_tokens=cache_creation,
            )


        @staticmethod
        def _billable_tokens(usage: Mapping[str, int]) -> int:
            return sum(
                max(0, int(usage.get(name, 0) or 0))
                for name in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read",
                    "cache_creation",
                )
            )


        def _attempt_actual_cost(
            self,
            reservation_id: str,
            usage: Mapping[str, int],
            fallback: float,
        ) -> float:
            price = self._attempt_price_version(reservation_id)
            if price is None or (
                "input_tokens" not in usage
                and "output_tokens" not in usage
            ):
                return max(0.0, float(fallback))
            return max(0.0, _cost_for_usage(price, usage))


        def _attempt_price_version(
            self,
            reservation_id: str,
        ) -> Optional[PriceVersion]:
            reservation = self._quota_reservation(reservation_id)
            return (
                reservation.price_version
                if reservation is not None else None
            )


        @staticmethod
        def _budget_scopes(context: GatewayContext) -> tuple[BudgetScopeRef, ...]:
            scopes: list[BudgetScopeRef] = []
            organization_id = str(
                context.metadata.get("organization_id") or "").strip()
            if organization_id:
                scopes.append(BudgetScopeRef(
                    BudgetScopeKind.ORGANIZATION, organization_id))
            if context.project_id:
                scopes.append(BudgetScopeRef(
                    BudgetScopeKind.PROJECT, context.project_id))
            if context.task_id:
                scopes.append(BudgetScopeRef(
                    BudgetScopeKind.TASK, context.task_id))
            scopes.append(BudgetScopeRef(
                BudgetScopeKind.REQUEST, context.request_id))
            return tuple(scopes)


        def _retry_tokens_initial(self, context: GatewayContext) -> Optional[int]:
            budget_port = context.metadata.get("retry_token_budget")
            getter = getattr(budget_port, "retry_tokens_remaining", None)
            if callable(getter):
                try:
                    remaining = getter()
                except Exception:
                    remaining = None
                if remaining is not None:
                    return max(0, int(remaining))
            reserve = context.budget.retry_token_reserve
            return reserve

        @staticmethod
        def _retry_token_cost(request: LLMGatewayRequest) -> int:
            estimated = (
                int(request.estimated_input_tokens)
                + int(request.estimated_output_tokens)
            )
            return max(1, estimated)

        def _consume_attempt_budget(
            self,
            budget: LLMCallBudget,
            request: LLMGatewayRequest,
            *,
            retry: bool = False,
        ) -> LLMCallBudget:
            classification = self._attempt_budget_problem(
                budget, request, retry=retry)
            if classification is not None:
                raise LLMGatewayBudgetExhausted(classification)
            consumed = budget.consume_attempt()
            if (
                consumed.cost_remaining_usd is not None
                and request.estimated_cost_usd > 0
            ):
                consumed = consumed.consume_cost(request.estimated_cost_usd)
            if retry and consumed.retry_tokens_remaining is not None:
                needed = self._retry_token_cost(request)
                budget_port = request.context.metadata.get("retry_token_budget")
                consumer = getattr(budget_port, "consume_retry_tokens", None)
                if callable(consumer):
                    try:
                        accepted = bool(consumer(needed))
                    except Exception:
                        accepted = False
                    if not accepted:
                        raise LLMGatewayBudgetExhausted(_budget_exhausted(
                            "LLM retry token budget exhausted"))
                consumed = consumed.consume_retry_tokens(needed)
            return consumed


        def _attempt_budget_problem(
            self,
            budget: LLMCallBudget,
            request: LLMGatewayRequest,
            *,
            retry: bool = False,
        ) -> Optional[LLMErrorClassification]:
            if (
                budget.deadline_at is not None
                and self._now() >= budget.deadline_at
            ):
                return _budget_exhausted("LLM call deadline exhausted")
            if budget.attempts_remaining <= 0:
                return _budget_exhausted("LLM attempt budget exhausted")
            if (
                budget.cost_remaining_usd is not None
                and request.estimated_cost_usd > budget.cost_remaining_usd
            ):
                return _budget_exhausted("LLM cost budget exhausted")
            if retry and budget.retry_tokens_remaining is not None:
                if budget.retry_tokens_remaining < self._retry_token_cost(request):
                    return _budget_exhausted(
                        "LLM retry token budget exhausted")
            return None


        def _budget_guarantee(self, context: GatewayContext) -> BudgetGuarantee:
            value = context.metadata.get("budget_guarantee")
            if value is not None:
                if isinstance(value, BudgetGuarantee):
                    return value
                return BudgetGuarantee(str(value))
            policy = getattr(self.quota, "quota", None)
            if policy is not None:
                return BudgetGuarantee(policy.guarantee)
            return BudgetGuarantee.SOFT_BUDGET


        @classmethod
        def _request_cost_estimate(
            cls,
            context: GatewayContext,
            billing: BillingEstimate | None,
        ) -> float:
            return max(
                cls._estimated_cost(context),
                billing.max_billable_cost_usd if billing is not None else 0.0,
            )


        @staticmethod
        def _estimated_cost(context: GatewayContext) -> float:
            value = context.metadata.get("estimated_cost_usd", 0.0)
            try:
                return max(0.0, float(str(value)))
            except (TypeError, ValueError):
                return 0.0


        def _price_for_model(
            self,
            context: GatewayContext,
            model: str,
        ) -> Optional[PriceVersion]:
            explicit = self._explicit_price_version(context)
            if explicit is not None and (
                not model or explicit.model == model
            ):
                return explicit
            return _catalog_price_version(model)


        @staticmethod
        def _explicit_price_version(
            context: GatewayContext,
        ) -> Optional[PriceVersion]:
            value = context.metadata.get("price_version")
            return value if isinstance(value, PriceVersion) else None


        def _quota_reservation(
            self,
            reservation_id: str,
        ) -> Optional[QuotaReservation]:
            lookup = getattr(self.quota, "reservation", None)
            if not reservation_id or not callable(lookup):
                return None
            value = lookup(reservation_id)
            return value if isinstance(value, QuotaReservation) else None


        def reconcile_budget(
            self,
            record: BudgetReconciliationRecord,
        ) -> QuotaReservation:
            reconcile = getattr(self.quota, "reconcile", None)
            if self.quota is None or not callable(reconcile):
                raise LLMGatewayError(
                    "quota provider does not support budget reconciliation")
            result = reconcile(record)
            if not isinstance(result, QuotaReservation):
                raise LLMGatewayError(
                    "quota reconciliation returned an invalid reservation")
            return result


        @staticmethod
        def _metadata_int(context: GatewayContext, key: str) -> int:
            try:
                return max(0, int(str(context.metadata.get(key, 0))))
            except (TypeError, ValueError):
                return 0


        @staticmethod
        def _value_int(value: object) -> int:
            try:
                return max(0, int(str(value or 0)))
            except (TypeError, ValueError):
                return 0


        @staticmethod
        def _value_float(value: object) -> float:
            try:
                return max(0.0, float(str(value or 0.0)))
            except (TypeError, ValueError):
                return 0.0


        def _metadata_float(
            self,
            request: LLMGatewayRequest,
            key: str,
        ) -> float | None:
            for source in (request.metadata, request.context.metadata):
                if key not in source:
                    continue
                try:
                    return max(0.0, float(str(source[key])))
                except (TypeError, ValueError):
                    return None
            return None


        def _metadata_optional_bool(
            self,
            request: LLMGatewayRequest,
            key: str,
        ) -> bool | None:
            for source in (request.metadata, request.context.metadata):
                if key not in source:
                    continue
                value = source[key]
                if isinstance(value, str):
                    return value.strip().lower() in {
                        "1", "true", "yes", "on",
                    }
                return bool(value)
            return None
