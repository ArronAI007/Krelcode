"""Budget guarantees, unknown holds, hierarchical scopes and reconciliation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence

import pytest

from krelcode.decision.agent.pricing import cost_for_usage, estimate_billing, price_version
from krelcode.decision.agent.turn.assemble.budget import BudgetLedger
from krelcode.contracts.application import TaskBudget
from krelcode.contracts.budget import (
    BudgetGrant,
    BudgetGuarantee,
    BudgetReconciliationRecord,
    BudgetScopeKind,
    BudgetScopeRef,
    PriceVersion,
)
from krelcode.contracts.gateway_decision import (
    QuotaReservationDenied,
    QuotaReservationStatus,
    TenantQuota,
)
from krelcode.contracts.gateway_request import GatewayContext
from krelcode.core.messages import Message
from krelcode.scheduling.gateway.llm import LLMGateway
from krelcode.scheduling.gateway.llm_errors import LLMGatewayDenied
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.scheduling.gateway.quota import InMemoryTenantQuota
from krelcode.decision.llm.base import EvidenceChannel, LLMEvent, ProviderCapabilities, StreamFinished, TextDelta, ToolSpec


class BudgetProvider:
    def __init__(self, usage: dict[str, int]) -> None:
        self.name = "budget"
        self.model = "gpt-4o-mini"
        self.capabilities = ProviderCapabilities()
        self.usage = dict(usage)
        self.calls = 0

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> AsyncIterator[LLMEvent]:
        self.calls += 1
        yield TextDelta("ok")
        yield StreamFinished(
            Message.assistant("ok"),
            usage=dict(self.usage),
        )


def _price() -> PriceVersion:
    version = price_version("gpt-4o-mini")
    assert version is not None
    return version


def _context(*, output_tokens: int | None = 10) -> GatewayContext:
    metadata: dict[str, object] = {
        "price_version": _price(),
    }
    if output_tokens is not None:
        metadata["max_output_tokens"] = output_tokens
    return GatewayContext(
        request_id="budget-request",
        tenant_id="tenant-budget",
        metadata=metadata,
    )


async def _drain(
    gateway: LLMGateway,
    context: GatewayContext,
) -> None:
    async for _event in gateway.stream(
        [Message.user("hello")],
        context=context,
    ):
        pass


def test_strict_budget_rejects_unknown_max_output_before_provider() -> None:
    provider = BudgetProvider({"input_tokens": 2, "output_tokens": 1})
    gateway = LLMGateway(
        {"budget": provider},
        quota=InMemoryTenantQuota(TenantQuota(
            guarantee=BudgetGuarantee.STRICT_BUDGET,
        )),
    )

    with pytest.raises(LLMGatewayDenied, match="max_billable"):
        asyncio.run(_drain(gateway, _context(output_tokens=None)))

    assert provider.calls == 0


def test_strict_budget_records_guarantee_limit_and_price_version() -> None:
    provider = BudgetProvider({"input_tokens": 2, "output_tokens": 1})
    metrics = InMemoryGatewayMetrics()
    quota = InMemoryTenantQuota(TenantQuota(
        guarantee=BudgetGuarantee.STRICT_BUDGET,
    ))
    gateway = LLMGateway(
        {"budget": provider},
        quota=quota,
        metrics=metrics,
    )

    asyncio.run(_drain(gateway, _context()))

    attempt = metrics.attempts[0]
    assert attempt.budget_guarantee == "strict_budget"
    assert attempt.budget_guarantee_after == "strict_budget"
    assert attempt.max_billable_tokens > 0
    assert attempt.max_billable_cost_usd > 0
    assert attempt.price_version == _price().version
    assert metrics.records[0].budget_guarantee == "strict_budget"


def test_actual_over_reserved_downgrades_strict_guarantee(caplog) -> None:
    provider = BudgetProvider({"input_tokens": 20, "output_tokens": 20})
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"budget": provider},
        quota=InMemoryTenantQuota(TenantQuota(
            guarantee=BudgetGuarantee.STRICT_BUDGET,
        )),
        metrics=metrics,
    )
    context = _context(output_tokens=1)

    with caplog.at_level("WARNING"):
        asyncio.run(_drain(gateway, context))

    attempt = metrics.attempts[0]
    assert attempt.overage_tokens > 0
    assert attempt.budget_guarantee_after == "bounded_hard_budget"
    assert metrics.records[0].budget_guarantee_after == (
        "bounded_hard_budget")
    assert any(
        getattr(event.kind, "value", event.kind) == "budget_overage"
        for event in metrics.recovery_events
    )
    assert any("budget overage" in item.message for item in caplog.records)


def test_unknown_usage_holds_budget_until_reconciliation() -> None:
    price = _price()
    quota = InMemoryTenantQuota(TenantQuota(
        guarantee=BudgetGuarantee.STRICT_BUDGET,
    ))
    request = quota.begin_request(
        "tenant-budget",
        request_id="unknown-request",
        estimated_tokens=10,
        estimated_cost_usd=1.0,
        max_billable_tokens=10,
        max_billable_cost_usd=1.0,
        guarantee=BudgetGuarantee.STRICT_BUDGET,
        price_version=price,
    )
    attempt_decision = quota.begin_attempt(
        request.reservation_id,
        "tenant-budget",
        attempt_id="attempt-1",
        attempt_index=0,
        estimated_tokens=10,
        estimated_cost_usd=1.0,
        max_billable_tokens=10,
        max_billable_cost_usd=1.0,
        price_version=price,
    )
    attempt_id = str(attempt_decision.metadata["reservation_id"])
    attempt = quota.settle_attempt(
        attempt_id,
        tokens=0,
        cost_usd=0.0,
        usage_known=False,
    )
    request = quota.settle_request(request.reservation_id)

    assert attempt.status is QuotaReservationStatus.UNKNOWN_HOLD
    assert request.status is QuotaReservationStatus.UNKNOWN_HOLD
    assert request.unknown_hold is True
    assert quota.snapshot("tenant-budget")["active"] == 1
    assert quota.snapshot("tenant-budget")["tokens_in_window"] == 10

    reconciled = quota.reconcile(BudgetReconciliationRecord(
        reservation_id=attempt_id,
        actual_tokens=4,
        actual_cost_usd=0.2,
        source="provider_bill",
        price_version=price,
    ))
    assert reconciled.status is QuotaReservationStatus.SETTLED
    assert quota.snapshot("tenant-budget")["active"] == 0
    assert quota.snapshot("tenant-budget")["tokens_in_window"] == 4


def test_hierarchical_scope_failure_rolls_back_every_layer() -> None:
    org = BudgetScopeRef(BudgetScopeKind.ORGANIZATION, "org-1")
    project = BudgetScopeRef(BudgetScopeKind.PROJECT, "project-1")
    task = BudgetScopeRef(BudgetScopeKind.TASK, "task-1")
    quota = InMemoryTenantQuota(
        TenantQuota(guarantee=BudgetGuarantee.STRICT_BUDGET),
        grants=(
            BudgetGrant(org, max_tokens=100, max_cost_usd=10.0),
            BudgetGrant(project, max_tokens=50, max_cost_usd=5.0),
            BudgetGrant(task, max_tokens=30, max_cost_usd=3.0),
        ),
    )
    price = _price()

    with pytest.raises(QuotaReservationDenied):
        quota.begin_request(
            "tenant-budget",
            request_id="too-large",
            estimated_tokens=40,
            estimated_cost_usd=0.4,
            max_billable_tokens=40,
            max_billable_cost_usd=0.4,
            guarantee=BudgetGuarantee.STRICT_BUDGET,
            scopes=(org, project, task),
            price_version=price,
        )

    assert all(
        item["tokens"] == 0 and item["cost_usd"] == 0
        for item in quota.scopes_snapshot().values()
    )

    request = quota.begin_request(
        "tenant-budget",
        request_id="fits",
        estimated_tokens=20,
        estimated_cost_usd=0.2,
        max_billable_tokens=20,
        max_billable_cost_usd=0.2,
        guarantee=BudgetGuarantee.STRICT_BUDGET,
        scopes=(org, project, task),
        price_version=price,
    )
    attempt = quota.begin_attempt(
        request.reservation_id,
        "tenant-budget",
        attempt_id="attempt-fits",
        attempt_index=0,
        max_billable_tokens=20,
        max_billable_cost_usd=0.2,
        price_version=price,
    )
    quota.settle_attempt(
        str(attempt.metadata["reservation_id"]),
        tokens=15,
        cost_usd=0.15,
    )
    quota.settle_request(request.reservation_id)

    assert quota.scopes_snapshot()[org.key]["tokens"] == 15
    assert quota.scopes_snapshot()[project.key]["tokens"] == 15
    assert quota.scopes_snapshot()[task.key]["tokens"] == 15


def test_price_version_and_cache_breakdown_are_explicit() -> None:
    version = price_version("gpt-4o-mini")
    assert version is not None
    estimate = estimate_billing(
        "gpt-4o-mini",
        input_tokens=1_000,
        max_output_tokens=500,
        cache_read_tokens=200,
        cache_creation_tokens=100,
    )
    assert estimate is not None
    assert estimate.price_version == version
    assert estimate.max_billable_tokens == 1_800

    ledger = BudgetLedger(
        TaskBudget(max_cost_usd=1.0),
        model="gpt-4o-mini",
        guarantee=BudgetGuarantee.SOFT_BUDGET,
    )
    ledger.record_llm_usage({
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read": 50,
        "cache_creation": 10,
    })
    assert version.version in ledger.price_versions
    assert ledger.snapshot().guarantee is BudgetGuarantee.SOFT_BUDGET


def test_request_unknown_usage_without_attempt_stays_on_hold() -> None:
    quota = InMemoryTenantQuota(TenantQuota(
        guarantee=BudgetGuarantee.STRICT_BUDGET,
    ))
    request = quota.begin_request(
        "tenant-budget",
        request_id="no-attempt",
        estimated_tokens=10,
        estimated_cost_usd=1.0,
        max_billable_tokens=10,
        max_billable_cost_usd=1.0,
        guarantee=BudgetGuarantee.STRICT_BUDGET,
        price_version=_price(),
    )

    settled = quota.settle_request(
        request.reservation_id,
        tokens=0,
        cost_usd=0.0,
        usage_known=False,
    )

    assert settled.status is QuotaReservationStatus.UNKNOWN_HOLD
    assert settled.unknown_hold
    assert quota.snapshot("tenant-budget") == {
        "tenant_id": "tenant-budget",
        "layer": "llm",
        "active": 1,
        "requests_in_window": 1,
        "tokens_in_window": 10,
        "cost_in_window": 1.0,
    }


def test_supplier_reconciliation_is_idempotent_and_updates_scope_totals() -> None:
    org = BudgetScopeRef(BudgetScopeKind.ORGANIZATION, "org-bill")
    project = BudgetScopeRef(BudgetScopeKind.PROJECT, "project-bill")
    task = BudgetScopeRef(BudgetScopeKind.TASK, "task-bill")
    quota = InMemoryTenantQuota(
        TenantQuota(guarantee=BudgetGuarantee.STRICT_BUDGET),
        grants=(
            BudgetGrant(org, max_tokens=100, max_cost_usd=10.0),
            BudgetGrant(project, max_tokens=100, max_cost_usd=10.0),
            BudgetGrant(task, max_tokens=100, max_cost_usd=10.0),
        ),
    )
    price = _price()
    request = quota.begin_request(
        "tenant-budget",
        request_id="bill-request",
        task_id="task-bill",
        estimated_tokens=10,
        estimated_cost_usd=0.1,
        max_billable_tokens=10,
        max_billable_cost_usd=0.1,
        guarantee=BudgetGuarantee.STRICT_BUDGET,
        scopes=(org, project, task),
        price_version=price,
    )
    attempt = quota.begin_attempt(
        request.reservation_id,
        "tenant-budget",
        attempt_id="bill-attempt",
        attempt_index=0,
        max_billable_tokens=10,
        max_billable_cost_usd=0.1,
        price_version=price,
    )
    quota.settle_attempt(
        str(attempt.metadata["reservation_id"]),
        tokens=4,
        cost_usd=0.04,
    )
    quota.settle_request(request.reservation_id)

    record = BudgetReconciliationRecord(
        reservation_id=request.reservation_id,
        actual_tokens=6,
        actual_cost_usd=0.06,
        source="supplier_bill",
        record_id="bill-42",
        price_version=price,
        cache_read_tokens=2,
    )
    reconciled = quota.reconcile(record)
    repeated = quota.reconcile(record)

    assert reconciled.actual_tokens == 6
    assert repeated.actual_tokens == 6
    assert repeated.reconciliation_source == "supplier_bill"
    assert quota.snapshot("tenant-budget")["tokens_in_window"] == 6
    assert quota.scopes_snapshot()[org.key]["tokens"] == 6
    assert quota.scopes_snapshot()[project.key]["tokens"] == 6
    assert quota.scopes_snapshot()[task.key]["tokens"] == 6


def test_bounded_hard_budget_degrades_only_after_its_bounded_overage() -> None:
    def settle(tokens: int) -> BudgetGuarantee:
        quota = InMemoryTenantQuota(TenantQuota(
            guarantee=BudgetGuarantee.BOUNDED_HARD_BUDGET,
            bounded_overage_ratio=0.25,
        ))
        request = quota.begin_request(
            "tenant-budget",
            request_id=f"bounded-{tokens}",
            estimated_tokens=10,
            estimated_cost_usd=0.1,
            max_billable_tokens=10,
            max_billable_cost_usd=0.1,
            guarantee=BudgetGuarantee.BOUNDED_HARD_BUDGET,
            price_version=_price(),
        )
        settled = quota.settle_request(
            request.reservation_id,
            tokens=tokens,
            cost_usd=0.1,
        )
        return settled.guarantee_after

    assert settle(12) is BudgetGuarantee.BOUNDED_HARD_BUDGET
    assert settle(14) is BudgetGuarantee.SOFT_BUDGET


def test_scope_commit_failure_rolls_back_reservation_and_every_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = BudgetScopeRef(BudgetScopeKind.ORGANIZATION, "org-rollback")
    project = BudgetScopeRef(BudgetScopeKind.PROJECT, "project-rollback")
    task = BudgetScopeRef(BudgetScopeKind.TASK, "task-rollback")
    quota = InMemoryTenantQuota(
        TenantQuota(guarantee=BudgetGuarantee.STRICT_BUDGET),
        grants=(
            BudgetGrant(org, max_tokens=100, max_cost_usd=10.0),
            BudgetGrant(project, max_tokens=100, max_cost_usd=10.0),
            BudgetGrant(task, max_tokens=100, max_cost_usd=10.0),
        ),
    )

    def fail_commit(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected scope commit failure")

    monkeypatch.setattr(
        quota, "_commit_scope_reservation_locked", fail_commit)

    with pytest.raises(RuntimeError, match="injected"):
        quota.begin_request(
            "tenant-budget",
            request_id="rollback",
            task_id="task-rollback",
            estimated_tokens=5,
            estimated_cost_usd=0.05,
            max_billable_tokens=5,
            max_billable_cost_usd=0.05,
            guarantee=BudgetGuarantee.STRICT_BUDGET,
            scopes=(org, project, task),
            price_version=_price(),
        )

    assert quota.snapshot("tenant-budget")["active"] == 0
    assert quota.snapshot("tenant-budget")["tokens_in_window"] == 0
    assert all(
        item["tokens"] == 0 and item["cost_usd"] == 0
        for item in quota.scopes_snapshot().values()
    )


def test_gateway_uses_catalog_price_and_cache_factors_for_actual_cost() -> None:
    usage = {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read": 50,
        "cache_creation": 10,
    }
    provider = BudgetProvider(usage)
    metrics = InMemoryGatewayMetrics()
    quota = InMemoryTenantQuota(TenantQuota(
        guarantee=BudgetGuarantee.STRICT_BUDGET,
    ))
    gateway = LLMGateway(
        {"budget": provider},
        quota=quota,
        metrics=metrics,
    )
    context = GatewayContext(
        request_id="cached-price",
        tenant_id="tenant-budget",
        metadata={"max_output_tokens": 10},
    )

    asyncio.run(_drain(gateway, context))

    record = metrics.records[0]
    reservation = quota.reservation(record.request_reservation_id)
    assert reservation is not None
    expected = cost_for_usage(_price(), usage)
    assert reservation.actual_cost_usd == pytest.approx(expected)
    assert reservation.price_version == _price()
    assert record.budget_guarantee == "strict_budget"
    attempt = metrics.attempts[0]
    assert attempt.actual_cost_usd == pytest.approx(expected)
    assert attempt.cache_read_tokens == 50
    assert attempt.cache_creation_tokens == 10
    assert attempt.cache_effective_mode == "reported"
    assert attempt.token_savings_usd > 0
    assert attempt.creation_overhead_usd > 0
    assert attempt.net_token_savings_usd > 0
