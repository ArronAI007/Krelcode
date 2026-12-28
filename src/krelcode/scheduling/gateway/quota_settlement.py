"""Settlement and reconciliation accounting for tenant quota."""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

from krelcode.contracts.budget import (
    BudgetGuarantee,
    BudgetOverage,
    PriceVersion,
)
from krelcode.contracts.gateway_decision import (
    QuotaReservationScope,
    QuotaReservationStatus,
    TenantQuota,
)
from krelcode.contracts.gateway_decision import GatewayLayer, QuotaReservation
from .quota_models import (
    AdaptiveConcurrencyLimiter,
    ProviderRateLimiter,
    _TenantWindow,
    _UsageSample,
)

if TYPE_CHECKING:
    from krelcode.contracts.budget import BudgetScopeRef

logger = logging.getLogger(__name__)


class _QuotaSettlementMixin:
    quota: TenantQuota
    _lock: threading.RLock
    _windows: dict[tuple[str, GatewayLayer], _TenantWindow]
    _task_costs: dict[tuple[str, GatewayLayer, str], float]
    _provider_limiter: ProviderRateLimiter
    _adaptive_limiter: AdaptiveConcurrencyLimiter | None

    if TYPE_CHECKING:
        def _find_locked(
            self,
            reservation_id: str,
        ) -> tuple[QuotaReservation | None, _TenantWindow | None]: ...

        def _now(self) -> float: ...

        def _reserved_token_limit(
            self,
            reservation: QuotaReservation,
        ) -> int: ...

        def _reserved_cost_limit(
            self,
            reservation: QuotaReservation,
        ) -> float: ...

        def _adjust_scope_totals_locked(
            self,
            scopes: tuple[BudgetScopeRef, ...],
            *,
            reserved_tokens: int,
            reserved_cost: float,
            actual_tokens: int,
            actual_cost: float,
        ) -> None: ...

    def settle_attempt(
        self,
        attempt_reservation_id: str,
        *,
        tokens: int | None = None,
        cost_usd: float | None = None,
        usage_known: bool = True,
        price_version: PriceVersion | None = None,
    ) -> QuotaReservation:
        target = str(attempt_reservation_id or "").strip()
        if not target:
            raise KeyError("quota attempt_reservation_id 不能为空")
        with self._lock:
            current, _window = self._find_locked(target)
            if current is None:
                raise KeyError(f"未知 quota reservation: {target}")
            if current.scope is not QuotaReservationScope.ATTEMPT:
                raise ValueError(f"quota reservation 不是 attempt: {target}")
            return self._settle_attempt_locked(
                current,
                tokens=tokens,
                cost_usd=cost_usd,
                usage_known=usage_known,
                price_version=price_version,
            )

    def settle_request(
        self,
        request_reservation_id: str,
        *,
        tokens: int | None = None,
        cost_usd: float | None = None,
        usage_known: bool = True,
        price_version: PriceVersion | None = None,
    ) -> QuotaReservation:
        target = str(request_reservation_id or "").strip()
        if not target:
            raise KeyError("quota request_reservation_id 不能为空")
        with self._lock:
            current, window = self._find_locked(target)
            if current is None or window is None:
                raise KeyError(f"未知 quota reservation: {target}")
            if current.scope is not QuotaReservationScope.REQUEST:
                raise ValueError(f"quota reservation 不是 request: {target}")
            return self._settle_request_locked(
                window,
                current,
                tokens=tokens,
                cost_usd=cost_usd,
                usage_known=usage_known,
                price_version=price_version,
            )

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
    ) -> QuotaReservation:
        if current.status is QuotaReservationStatus.SETTLED and not (
            allow_reconcile
        ):
            return current
        actual_tokens = (
            max(0, int(tokens))
            if tokens is not None else current.estimated_tokens
        )
        actual_cost = (
            max(0.0, float(cost_usd))
            if cost_usd is not None else current.estimated_cost_usd
        )
        overage_tokens, overage_cost, guarantee_after = (
            self._overage_for(
                current, actual_tokens, actual_cost)
            if usage_known else (0, 0.0, current.guarantee)
        )
        guarantee_after = self._weaker_guarantee(
            guarantee_after, current.guarantee_after)
        reconciled = (
            allow_reconcile
            and (
                current.reconciled_at > 0
                or source != "gateway"
            )
        )
        settled = QuotaReservation(
            reservation_id=current.reservation_id,
            tenant_id=current.tenant_id,
            layer=current.layer,
            estimated_tokens=current.estimated_tokens,
            estimated_cost_usd=current.estimated_cost_usd,
            actual_tokens=actual_tokens,
            actual_cost_usd=actual_cost,
            status=(
                QuotaReservationStatus.SETTLED
                if usage_known else QuotaReservationStatus.UNKNOWN_HOLD
            ),
            scope=current.scope,
            parent_reservation_id=current.parent_reservation_id,
            attempt_id=current.attempt_id,
            attempt_index=current.attempt_index,
            provider=current.provider,
            model=current.model,
            started_at=current.started_at,
            settled_at=self._now(),
            max_billable_tokens=current.max_billable_tokens,
            max_billable_cost_usd=current.max_billable_cost_usd,
            bounded_overage_ratio=current.bounded_overage_ratio,
            guarantee=current.guarantee,
            guarantee_after=guarantee_after,
            overage_tokens=overage_tokens,
            overage_cost_usd=overage_cost,
            unknown_hold=not usage_known,
            scopes=current.scopes,
            price_version=price_version or current.price_version,
            reconciliation_source=(
                source if reconciled else
                current.reconciliation_source),
            reconciled_at=(
                (observed_at or self._now())
                if reconciled else current.reconciled_at),
            reconciliation_variance_tokens=(
                abs(actual_tokens - current.actual_tokens)
                if reconciled else current.reconciliation_variance_tokens),
            reconciliation_variance_cost_usd=(
                abs(actual_cost - current.actual_cost_usd)
                if reconciled else current.reconciliation_variance_cost_usd),
            metadata=self._metadata_with(
                current,
                reconciliation_source=(
                    source if reconciled else
                    current.reconciliation_source),
            ),
        )
        _parent, window = self._find_locked(
            current.parent_reservation_id)
        if window is not None:
            assert window.reservations is not None
            window.reservations[current.reservation_id] = settled
        return settled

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
    ) -> QuotaReservation:
        if current.status is QuotaReservationStatus.SETTLED and not (
            allow_reconcile
        ):
            return current
        return self._finalize_root_locked(
            window,
            current,
            tokens=tokens,
            cost_usd=cost_usd,
            usage_known=usage_known,
            price_version=price_version,
            include_children=True,
            prefer_supplied=prefer_supplied,
            allow_reconcile=allow_reconcile,
            source=source,
            observed_at=observed_at,
        )

    def _finalize_root_locked(
        self,
        window: _TenantWindow,
        current: QuotaReservation,
        *,
        tokens: int | None,
        cost_usd: float | None,
        usage_known: bool,
        price_version: PriceVersion | None,
        include_children: bool,
        prefer_supplied: bool,
        allow_reconcile: bool,
        source: str = "gateway",
        observed_at: float = 0.0,
    ) -> QuotaReservation:
        if current.status is QuotaReservationStatus.SETTLED and not (
            allow_reconcile
        ):
            return current
        already_accounted = self._is_accounted(current)
        reservations = window.reservations or {}
        children: list[QuotaReservation] = []
        if include_children:
            for child in reservations.values():
                if child.parent_reservation_id != current.reservation_id:
                    continue
                if child.status is QuotaReservationStatus.RESERVED:
                    child = self._settle_attempt_locked(
                        child,
                        tokens=None,
                        cost_usd=None,
                        usage_known=False,
                        price_version=None,
                    )
                children.append(child)
        use_supplied = (
            prefer_supplied
            and (tokens is not None or cost_usd is not None)
        )
        if children and not use_supplied:
            actual_tokens = sum(item.actual_tokens for item in children)
            actual_cost = sum(item.actual_cost_usd for item in children)
            all_known = all(
                item.status is QuotaReservationStatus.SETTLED
                for item in children
            )
        else:
            actual_tokens = (
                max(0, int(tokens))
                if tokens is not None
                else current.estimated_tokens
            )
            actual_cost = (
                max(0.0, float(cost_usd))
                if cost_usd is not None
                else current.estimated_cost_usd
            )
            all_known = usage_known
        overage_tokens, overage_cost, guarantee_after = (
            self._overage_for(
                current, actual_tokens, actual_cost)
            if all_known else (0, 0.0, current.guarantee)
        )
        guarantee_after = self._weaker_guarantee(
            guarantee_after, current.guarantee_after)
        status = (
            QuotaReservationStatus.SETTLED
            if all_known else QuotaReservationStatus.UNKNOWN_HOLD
        )
        if all_known:
            self._account_root_actual_locked(
                window,
                current,
                actual_tokens=actual_tokens,
                actual_cost=actual_cost,
                already_accounted=already_accounted,
            )
        reconciled = (
            allow_reconcile
            or source != "gateway"
            or current.reconciled_at > 0
        )
        settled = QuotaReservation(
            reservation_id=current.reservation_id,
            tenant_id=current.tenant_id,
            layer=current.layer,
            estimated_tokens=current.estimated_tokens,
            estimated_cost_usd=current.estimated_cost_usd,
            actual_tokens=actual_tokens,
            actual_cost_usd=actual_cost,
            status=status,
            scope=current.scope,
            started_at=current.started_at,
            settled_at=self._now(),
            max_billable_tokens=current.max_billable_tokens,
            max_billable_cost_usd=current.max_billable_cost_usd,
            bounded_overage_ratio=current.bounded_overage_ratio,
            guarantee=current.guarantee,
            guarantee_after=guarantee_after,
            overage_tokens=overage_tokens,
            overage_cost_usd=overage_cost,
            unknown_hold=not all_known,
            scopes=current.scopes,
            price_version=price_version or current.price_version,
            reconciliation_source=(
                source if reconciled else current.reconciliation_source),
            reconciled_at=(
                (observed_at or self._now())
                if reconciled else current.reconciled_at),
            reconciliation_variance_tokens=(
                abs(actual_tokens - current.actual_tokens)
                if reconciled else current.reconciliation_variance_tokens),
            reconciliation_variance_cost_usd=(
                abs(actual_cost - current.actual_cost_usd)
                if reconciled else current.reconciliation_variance_cost_usd),
            metadata=self._metadata_with(
                current,
                accounted=all_known,
                reconciliation_source=(
                    source if reconciled else
                    current.reconciliation_source),
            ),
        )
        reservations[current.reservation_id] = settled
        return settled

    def _account_root_actual_locked(
        self,
        window: _TenantWindow,
        current: QuotaReservation,
        *,
        actual_tokens: int,
        actual_cost: float,
        already_accounted: bool,
    ) -> None:
        samples = window.samples
        assert samples is not None
        for index, sample in enumerate(samples):
            if sample.reservation_id != current.reservation_id:
                continue
            tokens = (
                actual_tokens
                if not already_accounted
                else max(0, sample.tokens - current.actual_tokens
                         + actual_tokens)
            )
            cost = (
                actual_cost
                if not already_accounted
                else max(0.0, sample.cost_usd
                         - current.actual_cost_usd + actual_cost)
            )
            samples[index] = _UsageSample(
                at=sample.at,
                requests=sample.requests,
                tokens=tokens,
                cost_usd=cost,
                task_id=sample.task_id,
                reservation_id=sample.reservation_id,
            )
            break
        task_id = str(current.metadata.get("task_id") or "")
        if task_id:
            task_key = (current.tenant_id, current.layer, task_id)
            if already_accounted:
                delta = actual_cost - current.actual_cost_usd
                self._task_costs[task_key] = max(
                    0.0,
                    self._task_costs.get(task_key, 0.0) + delta,
                )
            else:
                self._task_costs[task_key] = max(
                    0.0,
                    self._task_costs.get(task_key, 0.0)
                    - current.estimated_cost_usd
                    + actual_cost,
                )
        if current.scopes:
            if already_accounted:
                self._adjust_scope_totals_locked(
                    current.scopes,
                    reserved_tokens=current.actual_tokens,
                    reserved_cost=current.actual_cost_usd,
                    actual_tokens=actual_tokens,
                    actual_cost=actual_cost,
                )
            else:
                self._adjust_scope_totals_locked(
                    current.scopes,
                    reserved_tokens=self._reserved_token_limit(current),
                    reserved_cost=self._reserved_cost_limit(current),
                    actual_tokens=actual_tokens,
                    actual_cost=actual_cost,
                )
        if current.provider:
            if self._adaptive_limiter is not None:
                self._adaptive_limiter.release(current.provider)
            self._provider_limiter.settle(
                current.provider,
                current.reservation_id,
                actual_tokens,
                already_accounted=already_accounted,
                previous_tokens=current.actual_tokens,
            )
        if not already_accounted and window.active > 0:
            window.active -= 1

    @staticmethod
    def _is_accounted(reservation: QuotaReservation) -> bool:
        if "accounted" in reservation.metadata:
            return bool(reservation.metadata["accounted"])
        return reservation.status is QuotaReservationStatus.SETTLED

    @staticmethod
    def _metadata_with(
        reservation: QuotaReservation,
        **updates: object,
    ) -> dict[str, object]:
        metadata = dict(reservation.metadata)
        metadata.update(updates)
        return metadata

    @staticmethod
    def _weaker_guarantee(
        left: BudgetGuarantee | str,
        right: BudgetGuarantee | str,
    ) -> BudgetGuarantee:
        order = {
            BudgetGuarantee.RATE_LIMIT: 0,
            BudgetGuarantee.SOFT_BUDGET: 1,
            BudgetGuarantee.BOUNDED_HARD_BUDGET: 2,
            BudgetGuarantee.STRICT_BUDGET: 3,
        }
        left_value = BudgetGuarantee(left)
        right_value = BudgetGuarantee(right)
        return (
            left_value
            if order[left_value] <= order[right_value]
            else right_value
        )

    def _overage_for(
        self,
        reservation: QuotaReservation,
        actual_tokens: int,
        actual_cost: float,
    ) -> tuple[int, float, BudgetGuarantee]:
        token_limit = (
            reservation.max_billable_tokens
            or reservation.estimated_tokens)
        cost_limit = (
            reservation.max_billable_cost_usd
            or reservation.estimated_cost_usd)
        overage_tokens = max(0, actual_tokens - token_limit)
        overage_cost = max(0.0, actual_cost - cost_limit)
        guarantee_after = BudgetGuarantee(reservation.guarantee)
        has_overage = overage_tokens > 0 or overage_cost > 0
        if (
            has_overage
            and reservation.guarantee is BudgetGuarantee.STRICT_BUDGET
        ):
            guarantee_after = BudgetGuarantee.BOUNDED_HARD_BUDGET
        elif (
            has_overage
            and reservation.guarantee
            is BudgetGuarantee.BOUNDED_HARD_BUDGET
        ):
            ratio = max(0.0, float(self.quota.bounded_overage_ratio))
            max_tokens = token_limit * (1.0 + ratio)
            max_cost = cost_limit * (1.0 + ratio)
            if (
                actual_tokens > max_tokens + 1e-9
                or actual_cost > max_cost + 1e-12
            ):
                guarantee_after = BudgetGuarantee.SOFT_BUDGET
        if has_overage:
            overage = BudgetOverage(
                reservation_id=reservation.reservation_id,
                tokens=overage_tokens,
                cost_usd=overage_cost,
                guaranteed=reservation.guarantee,
                downgraded_to=guarantee_after,
            )
            logger.warning(
                "budget overage reservation=%s tokens=%d cost=%.6f "
                "guarantee=%s->%s",
                reservation.reservation_id,
                overage.tokens,
                overage.cost_usd,
                BudgetGuarantee(reservation.guarantee).value,
                BudgetGuarantee(guarantee_after).value,
            )
        return overage_tokens, overage_cost, guarantee_after


__all__ = ["_QuotaSettlementMixin"]
