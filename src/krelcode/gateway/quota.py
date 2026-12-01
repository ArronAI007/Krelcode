"""In-memory tenant quota implementation for gateway admission."""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass

from krelcode.contracts.gateway import (
    GatewayDecision,
    GatewayLayer,
    QuotaReservation,
    QuotaReservationDenied,
    QuotaReservationScope,
    QuotaReservationStatus,
    TenantQuota,
    TenantQuotaPort,
)


@dataclass(frozen=True)
class _UsageSample:
    at: float
    requests: int
    tokens: int
    cost_usd: float
    task_id: str = ""
    reservation_id: str = ""


@dataclass
class _TenantWindow:
    active: int = 0
    samples: deque[_UsageSample] | None = None
    reservations: dict[str, QuotaReservation] | None = None

    def __post_init__(self) -> None:
        if self.samples is None:
            self.samples = deque()
        if self.reservations is None:
            self.reservations = {}


class InMemoryTenantQuota(TenantQuotaPort):
    """Bounded per-tenant concurrency, request, token and cost admission.

    One instance can be shared by a gateway plane.  Separate LLM and MCP
    gateway instances should receive separate quota instances so a tool call
    cannot consume a model-token budget.
    """

    def __init__(
        self,
        quota: TenantQuota | None = None,
        *,
        window_seconds: float = 60.0,
        clock: object | None = None,
    ) -> None:
        self.quota = quota or TenantQuota()
        self.window_seconds = max(1.0, float(window_seconds))
        self._clock = clock
        self._windows: dict[tuple[str, GatewayLayer], _TenantWindow] = {}
        self._task_costs: dict[tuple[str, GatewayLayer, str], float] = {}
        self._lock = threading.RLock()

    def reserve(
        self,
        tenant_id: str,
        *,
        tokens: int = 0,
        cost_usd: float = 0.0,
        layer: GatewayLayer | str = GatewayLayer.LLM,
        task_id: str = "",
    ) -> GatewayDecision:
        tenant = str(tenant_id or "local").strip() or "local"
        requested_tokens = max(0, int(tokens))
        requested_cost = max(0.0, float(cost_usd))
        resolved_task_id = str(task_id or "").strip()
        resolved_layer = GatewayLayer(layer)
        now = self._now()
        with self._lock:
            window = self._windows.setdefault(
                (tenant, resolved_layer), _TenantWindow())
            samples = window.samples
            assert samples is not None
            self._prune(samples, now)
            requests = sum(item.requests for item in samples)
            used_tokens = sum(item.tokens for item in samples)
            if window.active >= self.quota.max_concurrent:
                return self._deny(
                    resolved_layer,
                    tenant,
                    "租户并发配额已耗尽",
                    remaining=0,
                )
            if requests + 1 > self.quota.max_requests_per_minute:
                return self._deny(
                    resolved_layer,
                    tenant,
                    "租户请求速率配额已耗尽",
                    remaining=0,
                )
            if used_tokens + requested_tokens > (
                self.quota.max_tokens_per_minute
            ):
                return self._deny(
                    resolved_layer,
                    tenant,
                    "租户 token 速率配额已耗尽",
                    remaining=max(
                        0,
                        self.quota.max_tokens_per_minute - used_tokens,
                    ),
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
                status=QuotaReservationStatus.RESERVED,
                started_at=now,
                metadata={"task_id": resolved_task_id},
            )
            if resolved_task_id:
                self._task_costs[
                    (tenant, resolved_layer, resolved_task_id)
                ] = self._task_costs.get(
                    (tenant, resolved_layer, resolved_task_id), 0.0
                ) + requested_cost
            remaining = min(
                max(0, self.quota.max_requests_per_minute - requests - 1),
                max(
                    0,
                    self.quota.max_tokens_per_minute
                    - used_tokens
                    - requested_tokens,
                ),
            )
            return GatewayDecision(
                layer=resolved_layer,
                allowed=True,
                route=f"tenant:{tenant}",
                quota_remaining=remaining,
                metadata={
                    "tenant_id": tenant,
                    "active": window.active,
                    "max_concurrent": self.quota.max_concurrent,
                    "requests_in_window": requests + 1,
                    "tokens_in_window": used_tokens + requested_tokens,
                    "reservation_id": reservation_id,
                    "task_id": resolved_task_id,
                },
            )

    def settle(
        self,
        reservation_id: str,
        *,
        tokens: int | None = None,
        cost_usd: float | None = None,
        usage_known: bool = True,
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
                    return self._settle_request_locked(window, current)
                if (
                    current.scope is QuotaReservationScope.ATTEMPT
                    and bool(current.metadata.get("hierarchical"))
                ):
                    return self._settle_attempt_locked(
                        current,
                        tokens=tokens,
                        cost_usd=cost_usd,
                        usage_known=usage_known,
                    )
                if current.status is not QuotaReservationStatus.RESERVED:
                    return current
                samples = window.samples
                assert samples is not None
                actual_tokens = (
                    max(0, int(tokens))
                    if tokens is not None else current.estimated_tokens
                )
                actual_cost = (
                    max(0.0, float(cost_usd))
                    if cost_usd is not None else current.estimated_cost_usd
                )
                status = (
                    QuotaReservationStatus.SETTLED
                    if usage_known else QuotaReservationStatus.UNKNOWN
                )
                for index, sample in enumerate(samples):
                    if sample.reservation_id != target:
                        continue
                    samples[index] = _UsageSample(
                        at=sample.at,
                        requests=sample.requests,
                        tokens=actual_tokens,
                        cost_usd=actual_cost,
                        task_id=sample.task_id,
                        reservation_id=sample.reservation_id,
                    )
                    break
                settled = QuotaReservation(
                    reservation_id=current.reservation_id,
                    tenant_id=current.tenant_id,
                    layer=current.layer,
                    estimated_tokens=current.estimated_tokens,
                    estimated_cost_usd=current.estimated_cost_usd,
                    actual_tokens=actual_tokens,
                    actual_cost_usd=actual_cost,
                    status=status,
                    started_at=current.started_at,
                    settled_at=self._now(),
                    metadata=current.metadata,
                )
                reservations[target] = settled
                if current.metadata.get("task_id"):
                    task_key = (
                        current.tenant_id,
                        current.layer,
                        str(current.metadata["task_id"]),
                    )
                    self._task_costs[task_key] = max(
                        0.0,
                        self._task_costs.get(task_key, 0.0)
                        - current.estimated_cost_usd
                        + actual_cost,
                    )
                if window.active > 0:
                    window.active -= 1
                return settled
        raise KeyError(f"未知 quota reservation: {target}")

    def begin_request(
        self,
        tenant_id: str,
        *,
        request_id: str,
        task_id: str = "",
        estimated_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
    ) -> QuotaReservation:
        decision = self.reserve(
            tenant_id,
            tokens=estimated_tokens,
            cost_usd=estimated_cost_usd,
            layer=GatewayLayer.LLM,
            task_id=task_id,
        )
        if not decision.allowed:
            raise QuotaReservationDenied(decision)
        reservation_id = str(decision.metadata.get("reservation_id") or "")
        tenant = str(tenant_id or "local").strip() or "local"
        with self._lock:
            window = self._windows.get((tenant, GatewayLayer.LLM))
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
                status=current.status,
                scope=QuotaReservationScope.REQUEST,
                started_at=current.started_at,
                metadata={
                    **dict(current.metadata),
                    "request_id": str(request_id or ""),
                    "task_id": str(task_id or ""),
                    "hierarchical": True,
                },
            )
            assert window.reservations is not None
            window.reservations[reservation_id] = request
            return request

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
    ) -> GatewayDecision:
        parent_id = str(parent_reservation_id or "").strip()
        tenant = str(tenant_id or "local").strip() or "local"
        requested_tokens = max(0, int(estimated_tokens))
        requested_cost = max(0.0, float(estimated_cost_usd))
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
            reservations = window.reservations or {}
            children = [
                item for item in reservations.values()
                if item.parent_reservation_id == parent_id
            ]
            committed_tokens = sum(
                item.actual_tokens
                if item.status is not QuotaReservationStatus.RESERVED
                else item.estimated_tokens
                for item in children
            )
            committed_cost = sum(
                item.actual_cost_usd
                if item.status is not QuotaReservationStatus.RESERVED
                else item.estimated_cost_usd
                for item in children
            )
            if (
                parent.estimated_tokens > 0
                and committed_tokens + requested_tokens
                > parent.estimated_tokens
            ):
                return GatewayDecision(
                    layer=GatewayLayer.LLM,
                    allowed=False,
                    reason="request token 预算不足以启动新 attempt",
                    route="quota:attempt",
                    quota_remaining=max(
                        0, parent.estimated_tokens - committed_tokens),
                    metadata={"parent_reservation_id": parent_id},
                )
            if (
                parent.estimated_cost_usd > 0
                and committed_cost + requested_cost
                > parent.estimated_cost_usd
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
            attempt = QuotaReservation(
                reservation_id=reservation_id,
                tenant_id=tenant,
                layer=parent.layer,
                estimated_tokens=requested_tokens,
                estimated_cost_usd=requested_cost,
                status=QuotaReservationStatus.RESERVED,
                scope=QuotaReservationScope.ATTEMPT,
                parent_reservation_id=parent_id,
                attempt_id=str(attempt_id or ""),
                attempt_index=max(0, int(attempt_index)),
                provider=str(provider or ""),
                model=str(model or ""),
                started_at=now,
                metadata={
                    "task_id": str(task_id or parent.metadata.get(
                        "task_id") or ""),
                    "request_id": str(parent.metadata.get(
                        "request_id") or ""),
                    "hierarchical": True,
                },
            )
            assert window.reservations is not None
            window.reservations[reservation_id] = attempt
            return GatewayDecision(
                layer=GatewayLayer.LLM,
                allowed=True,
                route=f"attempt:{attempt_index}:{provider}/{model}",
                quota_remaining=max(
                    0,
                    parent.estimated_tokens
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
                },
            )

    def settle_attempt(
        self,
        attempt_reservation_id: str,
        *,
        tokens: int | None = None,
        cost_usd: float | None = None,
        usage_known: bool = True,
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
            )

    def settle_request(
        self,
        request_reservation_id: str,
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
            return self._settle_request_locked(window, current)

    def _settle_attempt_locked(
        self,
        current: QuotaReservation,
        *,
        tokens: int | None,
        cost_usd: float | None,
        usage_known: bool,
    ) -> QuotaReservation:
        if current.status is not QuotaReservationStatus.RESERVED:
            return current
        actual_tokens = (
            max(0, int(tokens))
            if tokens is not None else current.estimated_tokens
        )
        actual_cost = (
            max(0.0, float(cost_usd))
            if cost_usd is not None else current.estimated_cost_usd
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
                if usage_known else QuotaReservationStatus.UNKNOWN
            ),
            scope=current.scope,
            parent_reservation_id=current.parent_reservation_id,
            attempt_id=current.attempt_id,
            attempt_index=current.attempt_index,
            provider=current.provider,
            model=current.model,
            started_at=current.started_at,
            settled_at=self._now(),
            metadata=current.metadata,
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
    ) -> QuotaReservation:
        if current.status is not QuotaReservationStatus.RESERVED:
            return current
        reservations = window.reservations or {}
        children: list[QuotaReservation] = []
        for child in reservations.values():
            if child.parent_reservation_id != current.reservation_id:
                continue
            if child.status is QuotaReservationStatus.RESERVED:
                child = self._settle_attempt_locked(
                    child,
                    tokens=None,
                    cost_usd=None,
                    usage_known=False,
                )
            children.append(child)
        actual_tokens = sum(item.actual_tokens for item in children)
        actual_cost = sum(item.actual_cost_usd for item in children)
        all_known = bool(children) and all(
            item.status is QuotaReservationStatus.SETTLED
            for item in children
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
                if all_known else QuotaReservationStatus.UNKNOWN
            ),
            scope=current.scope,
            started_at=current.started_at,
            settled_at=self._now(),
            metadata=current.metadata,
        )
        reservations[current.reservation_id] = settled
        samples = window.samples
        assert samples is not None
        for index, sample in enumerate(samples):
            if sample.reservation_id != current.reservation_id:
                continue
            samples[index] = _UsageSample(
                at=sample.at,
                requests=sample.requests,
                tokens=actual_tokens,
                cost_usd=actual_cost,
                task_id=sample.task_id,
                reservation_id=sample.reservation_id,
            )
            break
        if current.metadata.get("task_id"):
            task_key = (
                current.tenant_id,
                current.layer,
                str(current.metadata["task_id"]),
            )
            self._task_costs[task_key] = max(
                0.0,
                self._task_costs.get(task_key, 0.0)
                - current.estimated_cost_usd
                + actual_cost,
            )
        if window.active > 0:
            window.active -= 1
        return settled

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

    @staticmethod
    def _deny(
        layer: GatewayLayer,
        tenant: str,
        reason: str,
        *,
        remaining: int | None,
    ) -> GatewayDecision:
        return GatewayDecision(
            layer=layer,
            allowed=False,
            reason=reason,
            route=f"tenant:{tenant}",
            quota_remaining=remaining,
            metadata={"tenant_id": tenant},
        )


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
    )


__all__ = ["InMemoryTenantQuota", "normalize_quota_decision"]
