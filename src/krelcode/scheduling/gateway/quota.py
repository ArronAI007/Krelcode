"""In-memory tenant quota implementation for gateway admission."""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping

from krelcode.contracts.budget import (
    BudgetGrant,
    BudgetGuarantee,
    BudgetPressureSignal,
    BudgetScopeRef,
    PriceVersion,
)
from krelcode.contracts.attribution import UsageAttribution
from krelcode.contracts.concurrency import ConcurrencySnapshot
from krelcode.contracts.gateway_decision import QuotaReservationDenied, QuotaReservationScope, QuotaReservationStatus, TenantQuota, GatewayDecision, GatewayLayer, QuotaReservation
from krelcode.contracts.gateway_ports import TenantQuotaPort
from .quota_models import (
    ProviderRateLimiter,
    _TenantWindow,
    _UsageSample,
    _WindowSnapshot,
)
from .quota_scopes import _QuotaScopeMixin
from .quota_settlement import _QuotaSettlementMixin


class InMemoryTenantQuota(
    _QuotaSettlementMixin,
    _QuotaScopeMixin,
    TenantQuotaPort,
):
    """Bounded per-tenant concurrency, request, token and cost admission.

    One instance can be shared by a gateway plane.  Separate LLM and MCP
    gateway instances should receive separate quota instances so a tool call
    cannot consume a model-token budget.
    """
    def __init__(
        self,
        quota: TenantQuota | None = None,
        *,
        grants: tuple[BudgetGrant, ...] | list[BudgetGrant] = (),
        window_seconds: float = 60.0,
        clock: object | None = None,
        provider_max_requests_per_minute: int = 0,
        provider_max_tokens_per_minute: int = 0,
        provider_limits: Mapping[str, tuple[int, int]] | None = None,
        priority_reserve_ratio: float = 0.0,
    ) -> None:
        self.quota = quota or TenantQuota()
        self.window_seconds = max(1.0, float(window_seconds))
        self._clock = clock
        self.priority_reserve_ratio = max(
            0.0, min(0.95, float(priority_reserve_ratio)))
        self._windows: dict[tuple[str, GatewayLayer], _TenantWindow] = {}
        self._task_costs: dict[tuple[str, GatewayLayer, str], float] = {}
        self._grants = {
            grant.scope.key: grant for grant in grants
        }
        self._scope_totals: dict[str, tuple[int, float]] = {}
        self._lock = threading.RLock()
        self._provider_limiter = ProviderRateLimiter(
            max_requests_per_minute=provider_max_requests_per_minute,
            max_tokens_per_minute=provider_max_tokens_per_minute,
            window_seconds=self.window_seconds,
            limits=provider_limits,
            clock=self._now,
        )
    def concurrency_snapshot(self) -> ConcurrencySnapshot:
        """Report Gateway admission concurrency without Runtime task counts."""
        with self._lock:
            by_layer: dict[str, int] = {}
            total = 0
            for (tenant_id, layer), window in self._windows.items():
                active = max(0, int(window.active))
                total += active
                by_layer[f"{tenant_id}:{GatewayLayer(layer).value}"] = active
        return ConcurrencySnapshot(
            gateway_inflight_requests=total,
            metadata={
                "definition": "reserved or in-flight Gateway attempts",
                "by_tenant_layer": by_layer,
            },
        )
    def reserve(
        self,
        tenant_id: str,
        *,
        tokens: int = 0,
        cost_usd: float = 0.0,
        layer: GatewayLayer | str = GatewayLayer.LLM,
        task_id: str = "",
        max_billable_tokens: int | None = None,
        max_billable_cost_usd: float | None = None,
        guarantee: BudgetGuarantee | str | None = None,
        price_version: PriceVersion | None = None,
        attribution: UsageAttribution | None = None,
        priority: str = "normal",
        scheduling_class: str = "normal",
    ) -> GatewayDecision:
        tenant = str(tenant_id or "local").strip() or "local"
        reserved_guarantee = (
            BudgetGuarantee(guarantee)
            if guarantee is not None
            else BudgetGuarantee(self.quota.guarantee)
        )
        if reserved_guarantee in (
            BudgetGuarantee.BOUNDED_HARD_BUDGET,
            BudgetGuarantee.STRICT_BUDGET,
        ) and (
            max_billable_tokens is None
            or max_billable_cost_usd is None
        ):
            return self._deny(
                GatewayLayer(layer),
                tenant,
                "严格预算缺少 max_billable_tokens/max_billable_cost",
                remaining=None,
                guarantee=reserved_guarantee,
            )
        if (
            reserved_guarantee is BudgetGuarantee.STRICT_BUDGET
            and price_version is None
        ):
            return self._deny(
                GatewayLayer(layer),
                tenant,
                "严格预算缺少价格版本",
                remaining=None,
                guarantee=reserved_guarantee,
            )
        billable_tokens = (
            max(0, int(max_billable_tokens))
            if max_billable_tokens is not None else max(0, int(tokens))
        )
        billable_cost = (
            max(0.0, float(max_billable_cost_usd))
            if max_billable_cost_usd is not None else max(0.0, float(cost_usd))
        )
        ceilings_apply = self._uses_billable_ceiling(
            reserved_guarantee)
        bounded_tokens, bounded_cost = self._bounded_limits(
            reserved_guarantee,
            billable_tokens if ceilings_apply else max(0, int(tokens)),
            billable_cost if ceilings_apply else max(0.0, float(cost_usd)),
        )
        requested_tokens = bounded_tokens
        requested_cost = bounded_cost
        resolved_task_id = str(task_id or "").strip()
        resolved_layer = GatewayLayer(layer)
        resolved_attribution = (
            attribution or UsageAttribution(
                tenant_id=tenant,
                task_id=resolved_task_id,
            )
        ).merged(
            tenant_id=tenant,
            task_id=resolved_task_id,
        )
        now = self._now()
        with self._lock:
            window = self._windows.setdefault(
                (tenant, resolved_layer), _TenantWindow())
            samples = window.samples
            assert samples is not None
            self._prune(samples, now)
            requests = sum(item.requests for item in samples)
            used_tokens = sum(item.tokens for item in samples)
            mc, mr, mt, priority_reserved, pname, sname = self._priority_limits_locked(priority, scheduling_class)
            priority_meta = {"priority": pname, "scheduling_class": sname, "priority_reserve_applied": priority_reserved}
            if window.active >= mc:
                return self._deny(
                    resolved_layer,
                    tenant,
                    ("低优先级任务并发配额受限（已为高优先级保留配额）"
                     if priority_reserved else "租户并发配额已耗尽"),
                    remaining=0,
                    guarantee=reserved_guarantee,
                    metadata=priority_meta,
                )
            if requests + 1 > mr:
                return self._deny(
                    resolved_layer,
                    tenant,
                    ("低优先级任务请求速率受限（已为高优先级保留配额）"
                     if priority_reserved else "租户请求速率配额已耗尽"),
                    remaining=0,
                    guarantee=reserved_guarantee,
                    metadata=priority_meta,
                )
            if used_tokens + requested_tokens > mt:
                return self._deny(
                    resolved_layer,
                    tenant,
                    ("低优先级任务 token 速率受限（已为高优先级保留配额）"
                     if priority_reserved else "租户 token 速率配额已耗尽"),
                    remaining=max(0, mt - used_tokens),
                    guarantee=reserved_guarantee,
                    metadata=priority_meta,
                )
            if (
                requested_cost > 0
                and self.quota.max_cost_usd_per_task is not None
            ):
                prior_cost = self._task_costs.get(
                    (tenant, resolved_layer, resolved_task_id), 0.0)
                if (
                    resolved_task_id
                    and prior_cost + requested_cost
                    > self.quota.max_cost_usd_per_task
                ) or (
                    not resolved_task_id
                    and requested_cost > self.quota.max_cost_usd_per_task
                ):
                    return self._deny(
                        resolved_layer,
                        tenant,
                        "单任务成本预算已耗尽",
                        remaining=None,
                        guarantee=reserved_guarantee,
                    )
            reservation_id = f"quota-{uuid.uuid4().hex[:16]}"
            window.active += 1
            sample = _UsageSample(
                at=now,
                requests=1,
                tokens=requested_tokens,
                cost_usd=requested_cost,
                task_id=resolved_task_id,
                reservation_id=reservation_id,
            )
            samples.append(sample)
            assert window.reservations is not None
            window.reservations[reservation_id] = QuotaReservation(
                reservation_id=reservation_id,
                tenant_id=tenant,
                layer=resolved_layer,
                estimated_tokens=requested_tokens,
                estimated_cost_usd=requested_cost,
                max_billable_tokens=(
                    billable_tokens if ceilings_apply else 0),
                max_billable_cost_usd=(
                    billable_cost if ceilings_apply else 0.0),
                bounded_overage_ratio=(
                    self.quota.bounded_overage_ratio
                    if reserved_guarantee
                    is BudgetGuarantee.BOUNDED_HARD_BUDGET else 0.0
                ),
                guarantee=reserved_guarantee,
                guarantee_after=reserved_guarantee,
                price_version=price_version,
                status=QuotaReservationStatus.RESERVED,
                started_at=now,
                metadata={
                    "task_id": resolved_task_id,
                    "usage_attribution": resolved_attribution.to_dict(),
                },
            )
            if resolved_task_id:
                self._task_costs[
                    (tenant, resolved_layer, resolved_task_id)
                ] = self._task_costs.get(
                    (tenant, resolved_layer, resolved_task_id), 0.0
                ) + requested_cost
            remaining = min(
                max(0, mr - requests - 1),
                max(0, mt - used_tokens - requested_tokens),
            )
            pressure = self._budget_pressure_signals(
                requests=requests + 1,
                used_tokens=used_tokens + requested_tokens,
                requested_cost=requested_cost,
                prior_task_cost=(
                    self._task_costs.get(
                        (tenant, resolved_layer, resolved_task_id), 0.0)
                    if resolved_task_id else 0.0
                ),
                attribution=resolved_attribution,
                guarantee=reserved_guarantee,
            )
            return GatewayDecision(
                layer=resolved_layer,
                allowed=True,
                route=f"tenant:{tenant}",
                quota_remaining=remaining,
                budget_guarantee=reserved_guarantee,
                metadata={
                    "tenant_id": tenant,
                    "active": window.active,
                    "max_concurrent": self.quota.max_concurrent,
                    "priority": pname,
                    "scheduling_class": sname,
                    "priority_reserve_applied": priority_reserved,
                    "requests_in_window": requests + 1,
                    "tokens_in_window": used_tokens + requested_tokens,
                    "reservation_id": reservation_id,
                    "task_id": resolved_task_id,
                    "budget_guarantee": reserved_guarantee.value,
                    "max_billable_tokens": (
                        billable_tokens if ceilings_apply else 0),
                    "max_billable_cost_usd": (
                        billable_cost if ceilings_apply else 0.0),
                    "bounded_overage_ratio": (
                        self.quota.bounded_overage_ratio
                        if reserved_guarantee
                        is BudgetGuarantee.BOUNDED_HARD_BUDGET else 0.0
                    ),
                    "budget_pressure": [
                        item.to_dict() for item in pressure
                    ],
                    "usage_attribution": resolved_attribution.to_dict(),
                },
            )
    def settle(
        self,
        reservation_id: str,
        *,
        tokens: int | None = None,
        cost_usd: float | None = None,
        usage_known: bool = True,
        price_version: PriceVersion | None = None,
    ) -> QuotaReservation:
        target = str(reservation_id or "").strip()
        if not target:
            raise KeyError("quota reservation_id 不能为空")
        with self._lock:
            for key, window in self._windows.items():
                reservations = window.reservations or {}
                current = reservations.get(target)
                if current is None:
                    continue
                if (
                    current.scope is QuotaReservationScope.REQUEST
                    and bool(current.metadata.get("hierarchical"))
                ):
                    return self._settle_request_locked(
                        window,
                        current,
                        tokens=tokens,
                        cost_usd=cost_usd,
                        usage_known=usage_known,
                        price_version=price_version,
                        prefer_supplied=True,
                    )
                if (
                    current.scope is QuotaReservationScope.ATTEMPT
                    and bool(current.metadata.get("hierarchical"))
                ):
                    return self._settle_attempt_locked(
                        current,
                        tokens=tokens,
                        cost_usd=cost_usd,
                        usage_known=usage_known,
                        price_version=price_version,
                    )
                return self._finalize_root_locked(
                    window,
                    current,
                    tokens=tokens,
                    cost_usd=cost_usd,
                    usage_known=usage_known,
                    price_version=price_version,
                    include_children=False,
                    prefer_supplied=True,
                    allow_reconcile=False,
                )
        raise KeyError(f"未知 quota reservation: {target}")
    def begin_request(
        self,
        tenant_id: str,
        *,
        request_id: str,
        task_id: str = "",
        estimated_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        max_billable_tokens: int | None = None,
        max_billable_cost_usd: float | None = None,
        guarantee: BudgetGuarantee | str = BudgetGuarantee.SOFT_BUDGET,
        scopes: tuple[BudgetScopeRef, ...] = (),
        price_version: PriceVersion | None = None,
        attribution: UsageAttribution | None = None,
        provider: str = "",
        priority: str = "normal",
        scheduling_class: str = "normal",
    ) -> QuotaReservation:
        tenant = str(tenant_id or "local").strip() or "local"
        resolved_guarantee = BudgetGuarantee(guarantee)
        if resolved_guarantee in (
            BudgetGuarantee.BOUNDED_HARD_BUDGET,
            BudgetGuarantee.STRICT_BUDGET,
        ) and (
            max_billable_tokens is None
            or max_billable_cost_usd is None
        ):
            raise QuotaReservationDenied(GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=False,
                reason=(
                    "严格预算缺少 max_billable_tokens/"
                    "max_billable_cost_usd"
                ),
                route="quota:request",
                budget_guarantee=resolved_guarantee,
            ))
        if (
            resolved_guarantee is BudgetGuarantee.STRICT_BUDGET
            and price_version is None
        ):
            raise QuotaReservationDenied(GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=False,
                reason="严格预算缺少价格版本",
                route="quota:request",
                budget_guarantee=resolved_guarantee,
            ))
        normalized_scopes = tuple(dict.fromkeys(
            scope for scope in scopes if scope))
        billed_tokens = (
            max(0, int(max_billable_tokens))
            if max_billable_tokens is not None
            else max(0, int(estimated_tokens))
        )
        billed_cost = (
            max(0.0, float(max_billable_cost_usd))
            if max_billable_cost_usd is not None
            else max(0.0, float(estimated_cost_usd))
        )
        ceilings_apply = self._uses_billable_ceiling(resolved_guarantee)
        proposed_tokens = billed_tokens if ceilings_apply else max(
            0, int(estimated_tokens))
        proposed_cost = billed_cost if ceilings_apply else max(
            0.0, float(estimated_cost_usd))
        reserved_tokens, reserved_cost = self._bounded_limits(
            resolved_guarantee, proposed_tokens, proposed_cost)
        with self._lock:
            window_key = (tenant, GatewayLayer.LLM)
            window = self._windows.get(window_key)
            window_state = (
                _WindowSnapshot(
                    active=window.active,
                    samples=tuple(window.samples or ()),
                    reservations=dict(window.reservations or {}),
                )
                if window is not None else None
            )
            task_costs = dict(self._task_costs)
            scope_totals = dict(self._scope_totals)
            scope_reason = self._check_scope_capacity_locked(
                normalized_scopes,
                tokens=reserved_tokens,
                cost_usd=reserved_cost,
                guarantee=resolved_guarantee,
            )
            if scope_reason:
                raise QuotaReservationDenied(GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason=scope_reason,
                    route="quota:scope",
                    budget_guarantee=resolved_guarantee,
                    metadata={
                        "scopes": [
                            scope.key for scope in normalized_scopes
                        ],
                    },
                ))
            self._check_provider_rate_locked(
                provider, reserved_tokens, guarantee=resolved_guarantee)
            try:
                decision = self.reserve(
                    tenant,
                    tokens=reserved_tokens,
                    cost_usd=reserved_cost,
                    layer=GatewayLayer.LLM,
                    task_id=task_id,
                    max_billable_tokens=billed_tokens,
                    max_billable_cost_usd=billed_cost,
                    guarantee=resolved_guarantee,
                    price_version=price_version,
                    attribution=attribution,
                    priority=priority,
                    scheduling_class=scheduling_class,
                )
                if not decision.allowed:
                    raise QuotaReservationDenied(decision)
                reservation_id = str(
                    decision.metadata.get("reservation_id") or "")
                window = self._windows.get(window_key)
                current = (
                    (window.reservations or {}).get(reservation_id)
                    if window is not None else None
                )
                if current is None or window is None:
                    raise RuntimeError(
                        "quota request reservation 创建后不可见")
                request = QuotaReservation(
                    reservation_id=current.reservation_id,
                    tenant_id=current.tenant_id,
                    layer=current.layer,
                    estimated_tokens=current.estimated_tokens,
                    estimated_cost_usd=current.estimated_cost_usd,
                    max_billable_tokens=(
                        billed_tokens if ceilings_apply
                        else current.max_billable_tokens),
                    max_billable_cost_usd=(
                        billed_cost if ceilings_apply
                        else current.max_billable_cost_usd),
                    bounded_overage_ratio=(
                        self.quota.bounded_overage_ratio
                        if resolved_guarantee
                        is BudgetGuarantee.BOUNDED_HARD_BUDGET else 0.0
                    ),
                    guarantee=resolved_guarantee,
                    guarantee_after=resolved_guarantee,
                    status=current.status,
                    scope=QuotaReservationScope.REQUEST,
                    provider=str(provider or "").strip(),
                    started_at=current.started_at,
                    scopes=normalized_scopes,
                    price_version=price_version,
                    metadata={
                        **dict(current.metadata),
                        "request_id": str(request_id or ""),
                        "task_id": str(task_id or ""),
                        "priority": str(priority or "normal"),
                        "scheduling_class": str(
                            scheduling_class or "normal"),
                        "hierarchical": True,
                        "budget_guarantee": resolved_guarantee.value,
                        "accounted": False,
                        "usage_attribution": (
                            attribution.to_dict()
                            if attribution is not None else {}
                        ),
                        "scopes": [
                            scope.key for scope in normalized_scopes
                        ],
                        "budget_pressure": decision.metadata.get(
                            "budget_pressure", []),
                    },
                )
                assert window.reservations is not None
                window.reservations[reservation_id] = request
                self._commit_scope_reservation_locked(
                    normalized_scopes,
                    tokens=reserved_tokens,
                    cost_usd=reserved_cost,
                )
                self._record_provider_rate_locked(
                    provider, reserved_tokens, reservation_id)
                return request
            except BaseException:
                if window_state is None:
                    self._windows.pop(window_key, None)
                else:
                    window = self._windows[window_key]
                    window.active = window_state.active
                    window.samples = deque(window_state.samples)
                    window.reservations = dict(
                        window_state.reservations)
                self._task_costs = task_costs
                self._scope_totals = scope_totals
                raise
    def begin_attempt(
        self,
        parent_reservation_id: str,
        tenant_id: str,
        *,
        attempt_id: str,
        attempt_index: int,
        task_id: str = "",
        provider: str = "",
        model: str = "",
        estimated_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        max_billable_tokens: int | None = None,
        max_billable_cost_usd: float | None = None,
        price_version: PriceVersion | None = None,
    ) -> GatewayDecision:
        parent_id = str(parent_reservation_id or "").strip()
        tenant = str(tenant_id or "local").strip() or "local"
        with self._lock:
            parent, window = self._find_locked(parent_id)
            if (
                parent is None
                or window is None
                or parent.scope is not QuotaReservationScope.REQUEST
            ):
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason="request 配额预留不存在",
                    route="quota:attempt",
                )
            if parent.tenant_id != tenant:
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason="attempt 与 request 租户不一致",
                    route="quota:attempt",
                )
            if parent.status is not QuotaReservationStatus.RESERVED:
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason="request 配额预留已结算",
                    route="quota:attempt",
                )
            ceilings_apply = self._uses_billable_ceiling(parent.guarantee)
            requested_tokens = (
                max(0, int(max_billable_tokens))
                if ceilings_apply and max_billable_tokens is not None
                else max(0, int(estimated_tokens))
            )
            requested_cost = (
                max(0.0, float(max_billable_cost_usd))
                if ceilings_apply and max_billable_cost_usd is not None
                else max(0.0, float(estimated_cost_usd))
            )
            base_tokens = requested_tokens
            base_cost = requested_cost
            requested_tokens, requested_cost = self._bounded_limits(
                parent.guarantee, requested_tokens, requested_cost)
            reservations = window.reservations or {}
            children = [
                item for item in reservations.values()
                if item.parent_reservation_id == parent_id
            ]
            committed_tokens = sum(
                self._reserved_token_limit(item)
                if item.status is QuotaReservationStatus.RESERVED
                else item.actual_tokens
                for item in children
            )
            committed_cost = sum(
                self._reserved_cost_limit(item)
                if item.status is QuotaReservationStatus.RESERVED
                else item.actual_cost_usd
                for item in children
            )
            parent_token_limit = self._reserved_token_limit(parent)
            parent_cost_limit = self._reserved_cost_limit(parent)
            if (
                parent_token_limit > 0
                and committed_tokens + requested_tokens
                > parent_token_limit
            ):
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason="request token 预算不足以启动新 attempt",
                    route="quota:attempt",
                    quota_remaining=max(
                        0, parent_token_limit - committed_tokens),
                    metadata={"parent_reservation_id": parent_id},
                )
            if (
                parent_cost_limit > 0
                and committed_cost + requested_cost
                > parent_cost_limit
            ):
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason="request 成本预算不足以启动新 attempt",
                    route="quota:attempt",
                    metadata={"parent_reservation_id": parent_id},
                )
            reservation_id = f"quota-{uuid.uuid4().hex[:16]}"
            now = self._now()
            resolved_price = price_version or parent.price_version
            attempt = QuotaReservation(
                reservation_id=reservation_id,
                tenant_id=tenant,
                layer=parent.layer,
                estimated_tokens=requested_tokens,
                estimated_cost_usd=requested_cost,
                max_billable_tokens=(
                    base_tokens if ceilings_apply else 0),
                max_billable_cost_usd=(
                    base_cost if ceilings_apply else 0.0),
                bounded_overage_ratio=(
                    self.quota.bounded_overage_ratio
                    if BudgetGuarantee(parent.guarantee)
                    is BudgetGuarantee.BOUNDED_HARD_BUDGET else 0.0
                ),
                guarantee=parent.guarantee,
                guarantee_after=parent.guarantee_after,
                status=QuotaReservationStatus.RESERVED,
                scope=QuotaReservationScope.ATTEMPT,
                parent_reservation_id=parent_id,
                attempt_id=str(attempt_id or ""),
                attempt_index=max(0, int(attempt_index)),
                provider=str(provider or ""),
                model=str(model or ""),
                started_at=now,
                scopes=parent.scopes,
                price_version=resolved_price,
                metadata={
                    "task_id": str(task_id or parent.metadata.get(
                        "task_id") or ""),
                    "request_id": str(parent.metadata.get(
                        "request_id") or ""),
                    "hierarchical": True,
                    "budget_guarantee": BudgetGuarantee(
                        parent.guarantee).value,
                    "price_version": (
                        resolved_price.version
                        if resolved_price is not None else ""
                    ),
                    "usage_attribution": parent.metadata.get(
                        "usage_attribution", {}),
                    "budget_pressure": parent.metadata.get(
                        "budget_pressure", []),
                },
            )
            assert window.reservations is not None
            window.reservations[reservation_id] = attempt
            return GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=True,
                route=f"attempt:{attempt_index}:{provider}/{model}",
                budget_guarantee=parent.guarantee,
                quota_remaining=max(
                    0,
                    parent_token_limit
                    - committed_tokens
                    - requested_tokens,
                ),
                metadata={
                    "reservation_id": reservation_id,
                    "parent_reservation_id": parent_id,
                    "attempt_id": str(attempt_id or ""),
                    "attempt_index": max(0, int(attempt_index)),
                    "provider": str(provider or ""),
                    "model": str(model or ""),
                    "max_billable_tokens": (
                        base_tokens if ceilings_apply else 0),
                    "max_billable_cost_usd": (
                        base_cost if ceilings_apply else 0.0),
                    "reserved_tokens": requested_tokens,
                    "reserved_cost_usd": requested_cost,
                    "budget_guarantee": BudgetGuarantee(
                        parent.guarantee).value,
                },
            )
    def _find_locked(
        self,
        reservation_id: str,
    ) -> tuple[QuotaReservation | None, _TenantWindow | None]:
        target = str(reservation_id or "").strip()
        for window in self._windows.values():
            found = (window.reservations or {}).get(target)
            if found is not None:
                return found, window
        return None, None
    def reservation(
        self,
        reservation_id: str,
    ) -> QuotaReservation | None:
        target = str(reservation_id or "").strip()
        with self._lock:
            for window in self._windows.values():
                found = (window.reservations or {}).get(target)
                if found is not None:
                    return found
        return None
    def release(
        self,
        tenant_id: str,
        *,
        layer: GatewayLayer | str = GatewayLayer.LLM,
    ) -> None:
        tenant = str(tenant_id or "local").strip() or "local"
        resolved_layer = GatewayLayer(layer)
        with self._lock:
            window = self._windows.get((tenant, resolved_layer))
            if window is not None and window.active > 0:
                window.active -= 1
    def snapshot(
        self,
        tenant_id: str,
        *,
        layer: GatewayLayer | str = GatewayLayer.LLM,
    ) -> dict[str, object]:
        tenant = str(tenant_id or "local").strip() or "local"
        resolved_layer = GatewayLayer(layer)
        now = self._now()
        with self._lock:
            window = self._windows.setdefault(
                (tenant, resolved_layer), _TenantWindow())
            samples = window.samples
            assert samples is not None
            self._prune(samples, now)
            return {
                "tenant_id": tenant,
                "layer": resolved_layer.value,
                "active": window.active,
                "requests_in_window": sum(
                    item.requests for item in samples),
                "tokens_in_window": sum(item.tokens for item in samples),
                "cost_in_window": sum(item.cost_usd for item in samples),
            }
    def _prune(
        self,
        samples: deque[_UsageSample],
        now: float,
    ) -> None:
        cutoff = now - self.window_seconds
        while samples and samples[0].at < cutoff:
            samples.popleft()
    def _now(self) -> float:
        if callable(self._clock):
            value = self._clock()
            try:
                return float(value)
            except (TypeError, ValueError):
                pass
        return time.monotonic()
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
def normalize_quota_decision(
    decision: object,
    layer: GatewayLayer,
) -> GatewayDecision:
    if not isinstance(decision, GatewayDecision):
        return GatewayDecision(
            layer=layer,
            allowed=False,
            reason="quota port 返回非法 decision",
        )
    return GatewayDecision(
        layer=layer,
        allowed=decision.allowed,
        reason=decision.reason,
        route=decision.route,
        quota_remaining=decision.quota_remaining,
        metadata=decision.metadata,
        budget_guarantee=decision.budget_guarantee,
    )
__all__ = ["InMemoryTenantQuota", "normalize_quota_decision"]
