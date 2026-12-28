"""Scope grants, bounded ceilings and supplier reconciliation."""

from __future__ import annotations

import math
import threading
from typing import TYPE_CHECKING

from krelcode.contracts.attribution import UsageAttribution
from krelcode.contracts.budget import (
    BudgetGrant,
    BudgetGuarantee,
    BudgetPressureSignal,
    BudgetReconciliationRecord,
    BudgetScopeKind,
    BudgetScopeRef,
    PriceVersion,
)
from krelcode.contracts.gateway_decision import (
    GatewayDecision,
    QuotaReservationDenied,
    QuotaReservationScope,
    QuotaReservationStatus,
    TenantQuota,
)
from krelcode.contracts.gateway_decision import GatewayLayer, QuotaReservation
from .quota_models import (
    AdaptiveConcurrencyLimiter,
    ProviderRateLimiter,
    _TenantWindow,
)

class _QuotaScopeMixin:
    quota: TenantQuota
    _lock: threading.RLock
    _windows: dict[tuple[str, GatewayLayer], _TenantWindow]
    _grants: dict[str, BudgetGrant]
    _scope_totals: dict[str, tuple[int, float]]
    _provider_limiter: ProviderRateLimiter
    _adaptive_limiter: AdaptiveConcurrencyLimiter | None
    priority_reserve_ratio: float
    window_seconds: float

    if TYPE_CHECKING:
        def _find_locked(
            self,
            reservation_id: str,
        ) -> tuple[QuotaReservation | None, _TenantWindow | None]: ...

        def _settle_attempt_locked(
            self,
            current: QuotaReservation,
            *,
            tokens: int | None,
            cost_usd: float | None,
            usage_known: bool,
            price_version: PriceVersion | None,
            allow_reconcile: bool = False,
            source: str = "gateway",
            observed_at: float = 0.0,
        ) -> QuotaReservation: ...

        def _now(self) -> float: ...

        def _settle_request_locked(
            self,
            window: _TenantWindow,
            current: QuotaReservation,
            *,
            tokens: int | None = None,
            cost_usd: float | None = None,
            usage_known: bool = True,
            price_version: PriceVersion | None = None,
            prefer_supplied: bool = False,
            allow_reconcile: bool = False,
            source: str = "gateway",
            observed_at: float = 0.0,
        ) -> QuotaReservation: ...

    def _reserve_adaptive_concurrency_locked(
        self,
        provider: str,
        *,
        layer: GatewayLayer,
        tenant: str,
        guarantee: BudgetGuarantee,
        metadata: dict[str, object],
    ) -> GatewayDecision | None:
        limiter = self._adaptive_limiter
        name = str(provider or "").strip()
        if limiter is None or not name:
            return None
        if limiter.try_acquire(name):
            return None
        return self._deny(
            layer,
            tenant,
            f"provider {name} 自适应并发上限已满",
            remaining=0,
            guarantee=guarantee,
            metadata={
                **metadata,
                "provider": name,
                "effective_limit": limiter.effective_limit(name),
            },
            route="quota:adaptive_concurrency",
        )

    def adaptive_concurrency_snapshot(
        self,
        provider: str,
    ) -> dict[str, object]:
        limiter = self._adaptive_limiter
        if limiter is None:
            return {"provider": str(provider or ""), "enabled": False}
        return limiter.snapshot(provider)

    def _priority_limits_locked(
        self,
        priority: str,
        scheduling_class: str,
    ) -> tuple[int, int, int, bool, str, str]:
        priority_name = (
            str(priority or "normal").strip().lower() or "normal")
        scheduling_name = (
            str(scheduling_class or "normal").strip().lower() or "normal")
        ratio = min(
            0.95, max(0.0, float(self.priority_reserve_ratio)))
        background = (
            priority_name == "low" or scheduling_name == "background")
        if not background or ratio <= 0.0:
            return (
                self.quota.max_concurrent,
                self.quota.max_requests_per_minute,
                self.quota.max_tokens_per_minute,
                False,
                priority_name,
                scheduling_name,
            )
        return (
            max(0, int(self.quota.max_concurrent * (1.0 - ratio))),
            max(0, int(self.quota.max_requests_per_minute * (1.0 - ratio))),
            max(0, int(self.quota.max_tokens_per_minute * (1.0 - ratio))),
            True,
            priority_name,
            scheduling_name,
        )

    @staticmethod
    def _deny(
        layer: GatewayLayer,
        tenant: str,
        reason: str,
        *,
        remaining: int | None,
        guarantee: BudgetGuarantee = BudgetGuarantee.SOFT_BUDGET,
        metadata: dict[str, object] | None = None,
        route: str = "",
    ) -> GatewayDecision:
        return GatewayDecision(
            layer=layer,
            allowed=False,
            reason=reason,
            route=route or f"tenant:{tenant}",
            quota_remaining=remaining,
            budget_guarantee=guarantee,
            metadata={"tenant_id": tenant, **(metadata or {})},
        )

    def _check_provider_rate_locked(
        self,
        provider: str,
        tokens: int,
        *,
        guarantee: BudgetGuarantee,
    ) -> None:
        name = str(provider or "").strip()
        if not name:
            return
        allowed, remaining, reason = self._provider_limiter.check(
            name, tokens, now=self._now())
        if allowed:
            return
        raise QuotaReservationDenied(GatewayDecision(
            layer=GatewayLayer.LLM,
            allowed=False,
            reason=reason,
            route="quota:provider_rate",
            quota_remaining=remaining,
            budget_guarantee=guarantee,
            metadata={"provider": name},
        ))

    def _record_provider_rate_locked(
        self,
        provider: str,
        tokens: int,
        reservation_id: str,
    ) -> None:
        name = str(provider or "").strip()
        if not name:
            return
        self._provider_limiter.record(
            name, tokens, reservation_id, now=self._now())

    def provider_quota_snapshot(self, provider: str) -> dict[str, object]:
        with self._lock:
            return self._provider_limiter.snapshot(provider)

    def scopes_snapshot(self) -> dict[str, dict[str, object]]:
        with self._lock:
            return {
                key: {
                    "tokens": self._scope_totals.get(key, (0, 0.0))[0],
                    "cost_usd": self._scope_totals.get(key, (0, 0.0))[1],
                    "max_tokens": grant.max_tokens,
                    "max_cost_usd": grant.max_cost_usd,
                    "guarantee": BudgetGuarantee(grant.guarantee).value,
                }
                for key, grant in self._grants.items()
            }

    def reconcile(
        self,
        record: BudgetReconciliationRecord,
    ) -> QuotaReservation:
        with self._lock:
            current, window = self._find_locked(record.reservation_id)
            if current is None or window is None:
                raise KeyError(
                    f"未知 quota reservation: {record.reservation_id}")
            if (
                not record.usage_known
                and current.status is QuotaReservationStatus.SETTLED
            ):
                return current
            price = record.price_version or current.price_version
            if current.scope is QuotaReservationScope.ATTEMPT:
                previous = current
                reconciled = self._settle_attempt_locked(
                    current,
                    tokens=record.actual_tokens,
                    cost_usd=record.actual_cost_usd,
                    usage_known=record.usage_known,
                    price_version=price,
                    allow_reconcile=True,
                    source=record.source,
                    observed_at=record.observed_at,
                )
                parent, parent_window = self._find_locked(
                    reconciled.parent_reservation_id)
                if parent is None or parent_window is None:
                    return reconciled
                if parent.status in (
                    QuotaReservationStatus.RESERVED,
                    QuotaReservationStatus.UNKNOWN_HOLD,
                ):
                    children = self._children_locked(
                        parent_window, parent.reservation_id)
                    if record.usage_known and children and all(
                        item.status is QuotaReservationStatus.SETTLED
                        for item in children
                    ):
                        return self._settle_request_locked(
                            parent_window,
                            parent,
                            usage_known=True,
                            price_version=price,
                            source=record.source,
                            observed_at=record.observed_at,
                        )
                    return reconciled
                if (
                    parent.status is QuotaReservationStatus.SETTLED
                    and previous.status is QuotaReservationStatus.SETTLED
                ):
                    token_delta = (
                        reconciled.actual_tokens - previous.actual_tokens)
                    cost_delta = (
                        reconciled.actual_cost_usd
                        - previous.actual_cost_usd)
                    if token_delta or abs(cost_delta) > 1e-12:
                        return self._settle_request_locked(
                            parent_window,
                            parent,
                            tokens=max(
                                0,
                                parent.actual_tokens + token_delta,
                            ),
                            cost_usd=max(
                                0.0,
                                parent.actual_cost_usd + cost_delta,
                            ),
                            usage_known=True,
                            price_version=price,
                            prefer_supplied=True,
                            allow_reconcile=True,
                            source=record.source,
                            observed_at=record.observed_at,
                        )
                return reconciled
            return self._settle_request_locked(
                window,
                current,
                tokens=record.actual_tokens,
                cost_usd=record.actual_cost_usd,
                usage_known=record.usage_known,
                price_version=price,
                prefer_supplied=True,
                allow_reconcile=True,
                source=record.source,
                observed_at=record.observed_at,
            )

    def _check_scope_capacity_locked(
        self,
        scopes: tuple[BudgetScopeRef, ...],
        *,
        tokens: int,
        cost_usd: float,
        guarantee: BudgetGuarantee,
    ) -> str:
        for scope in dict.fromkeys(sh for sh in scopes if sh):
            grant = self._grants.get(scope.key)
            if grant is None:
                if scope.kind is BudgetScopeKind.REQUEST:
                    continue
                if guarantee in (
                    BudgetGuarantee.BOUNDED_HARD_BUDGET,
                    BudgetGuarantee.STRICT_BUDGET,
                ):
                    return f"预算作用域未授权: {scope.key}"
                continue
            if (
                self._guarantee_rank(grant.guarantee)
                < self._guarantee_rank(guarantee)
            ):
                return (
                    f"预算作用域承诺不足: {scope.key} "
                    f"{BudgetGuarantee(grant.guarantee).value}"
                )
            used_tokens, used_cost = self._scope_totals.get(
                scope.key, (0, 0.0))
            if used_tokens + tokens > grant.max_tokens:
                return f"预算作用域 Token 不足: {scope.key}"
            if used_cost + cost_usd > grant.max_cost_usd + 1e-12:
                return f"预算作用域成本不足: {scope.key}"
        return ""

    @staticmethod
    def _guarantee_rank(
        guarantee: BudgetGuarantee | str,
    ) -> int:
        return {
            BudgetGuarantee.RATE_LIMIT: 0,
            BudgetGuarantee.SOFT_BUDGET: 1,
            BudgetGuarantee.BOUNDED_HARD_BUDGET: 2,
            BudgetGuarantee.STRICT_BUDGET: 3,
        }[BudgetGuarantee(guarantee)]

    @staticmethod
    def _uses_billable_ceiling(
        guarantee: BudgetGuarantee | str,
    ) -> bool:
        return BudgetGuarantee(guarantee) in {
            BudgetGuarantee.BOUNDED_HARD_BUDGET,
            BudgetGuarantee.STRICT_BUDGET,
        }

    def _bounded_limits(
        self,
        guarantee: BudgetGuarantee | str,
        tokens: int,
        cost_usd: float,
    ) -> tuple[int, float]:
        if BudgetGuarantee(guarantee) is not (
            BudgetGuarantee.BOUNDED_HARD_BUDGET
        ):
            return max(0, int(tokens)), max(0.0, float(cost_usd))
        ratio = max(0.0, float(self.quota.bounded_overage_ratio))
        return (
            int(math.ceil(max(0, tokens) * (1.0 + ratio))),
            max(0.0, float(cost_usd)) * (1.0 + ratio),
        )

    def _reserved_token_limit(
        self,
        reservation: QuotaReservation,
    ) -> int:
        if self._uses_billable_ceiling(reservation.guarantee):
            tokens, _ = self._bounded_limits(
                reservation.guarantee,
                reservation.max_billable_tokens,
                reservation.max_billable_cost_usd,
            )
            return tokens or reservation.estimated_tokens
        return reservation.estimated_tokens

    def _reserved_cost_limit(
        self,
        reservation: QuotaReservation,
    ) -> float:
        if self._uses_billable_ceiling(reservation.guarantee):
            _, cost = self._bounded_limits(
                reservation.guarantee,
                reservation.max_billable_tokens,
                reservation.max_billable_cost_usd,
            )
            return cost or reservation.estimated_cost_usd
        return reservation.estimated_cost_usd

    def _commit_scope_reservation_locked(
        self,
        scopes: tuple[BudgetScopeRef, ...],
        *,
        tokens: int,
        cost_usd: float,
    ) -> None:
        for scope in dict.fromkeys(sh for sh in scopes if sh):
            if scope.key not in self._grants:
                continue
            used_tokens, used_cost = self._scope_totals.get(
                scope.key, (0, 0.0))
            self._scope_totals[scope.key] = (
                used_tokens + tokens,
                used_cost + cost_usd,
            )

    def _adjust_scope_totals_locked(
        self,
        scopes: tuple[BudgetScopeRef, ...],
        *,
        reserved_tokens: int,
        reserved_cost: float,
        actual_tokens: int,
        actual_cost: float,
    ) -> None:
        for scope in dict.fromkeys(sh for sh in scopes if sh):
            if scope.key not in self._grants:
                continue
            used_tokens, used_cost = self._scope_totals.get(
                scope.key, (0, 0.0))
            self._scope_totals[scope.key] = (
                max(0, used_tokens - reserved_tokens + actual_tokens),
                max(0.0, used_cost - reserved_cost + actual_cost),
            )

    def _request_children(
        self,
        request_id: str,
    ) -> list[QuotaReservation]:
        with self._lock:
            return [
                item
                for window in self._windows.values()
                for item in self._children_locked(window, request_id)
            ]

    @staticmethod
    def _children_locked(
        window: _TenantWindow,
        request_id: str,
    ) -> list[QuotaReservation]:
        return [
            item
            for item in (window.reservations or {}).values()
            if item.parent_reservation_id == request_id
        ]


    def _budget_pressure_signals(
        self,
        *,
        requests: int,
        used_tokens: int,
        requested_cost: float,
        prior_task_cost: float,
        attribution: UsageAttribution,
        guarantee: BudgetGuarantee,
    ) -> tuple[BudgetPressureSignal, ...]:
        request_ratio = 1.0 - (
            requests / self.quota.max_requests_per_minute)
        token_ratio = 1.0 - (
            used_tokens / self.quota.max_tokens_per_minute)
        request_rate = requests / self.window_seconds
        token_rate = used_tokens / self.window_seconds
        signals = [
            BudgetPressureSignal(
                dimension="request_window",
                remaining_ratio=request_ratio,
                estimated_exhaustion_seconds=(
                    max(0, self.quota.max_requests_per_minute - requests)
                    / request_rate
                    if request_rate > 0 else None
                ),
                source="gateway",
                attribution=attribution,
                guarantee=guarantee,
            ),
            BudgetPressureSignal(
                dimension="token_window",
                remaining_ratio=token_ratio,
                estimated_exhaustion_seconds=(
                    max(0, self.quota.max_tokens_per_minute - used_tokens)
                    / token_rate
                    if token_rate > 0 else None
                ),
                source="gateway",
                attribution=attribution,
                guarantee=guarantee,
            ),
        ]
        task_limit = self.quota.max_cost_usd_per_task
        if task_limit is not None and task_limit > 0:
            signals.append(BudgetPressureSignal(
                dimension="task_cost",
                remaining_ratio=(
                    1.0 - (prior_task_cost + requested_cost) / task_limit),
                source="gateway",
                attribution=attribution,
                guarantee=guarantee,
            ))
        return tuple(signals)

__all__ = ["_QuotaScopeMixin"]
