"""Retry token reserve carved out of the total TaskBudget."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence

import pytest

from krelcode.contracts.application import TaskBudget
from krelcode.contracts.gateway_reliability import LLMCallBudget
from krelcode.contracts.gateway_request import GatewayContext
from krelcode.core.errors import LLMHTTPError
from krelcode.core.messages import Message
from krelcode.decision.agent.turn.assemble.budget import BudgetLedger
from krelcode.decision.llm.base import (
    EvidenceChannel,
    LLMEvent,
    ProviderCapabilities,
    StreamFinished,
    TextDelta,
    ToolSpec,
)
from krelcode.scheduling.gateway.llm import LLMGateway
from krelcode.scheduling.gateway.llm_errors import LLMGatewayBudgetExhausted
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics


class _FlakyProvider:
    def __init__(self, errors: Sequence[BaseException]) -> None:
        self.name = "primary"
        self.model = "primary-model"
        self.capabilities = ProviderCapabilities()
        self.errors = list(errors)
        self.calls = 0

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> AsyncIterator[LLMEvent]:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        yield TextDelta("ok")
        yield StreamFinished(
            Message.assistant("ok"),
            usage={"input_tokens": 2, "output_tokens": 1},
        )


def _context(
    *,
    budget: TaskBudget | None = None,
    call_budget: LLMCallBudget | None = None,
    metadata: dict[str, object] | None = None,
) -> GatewayContext:
    data = {"max_output_tokens": 10}
    data.update(metadata or {})
    return GatewayContext(
        request_id="retry-token-budget",
        tenant_id="tenant-a",
        metadata=data,
        budget=budget or TaskBudget(),
        call_budget=call_budget,
    )


async def _drain(gateway: LLMGateway, context: GatewayContext) -> None:
    async for _event in gateway.stream([Message.user("hello")], context=context):
        pass


def test_task_budget_splits_retry_reserve_from_total_tokens() -> None:
    budget = TaskBudget(max_tokens=1_000)
    assert budget.retry_token_ratio == 0.12
    assert budget.retry_token_reserve == 120
    assert budget.execution_token_limit == 880

    clamped_low = TaskBudget(max_tokens=1_000, retry_token_ratio=0.01)
    assert clamped_low.retry_token_ratio == 0.10
    assert clamped_low.retry_token_reserve == 100
    clamped_high = TaskBudget(max_tokens=1_000, retry_token_ratio=0.99)
    assert clamped_high.retry_token_ratio == 0.15
    assert clamped_high.retry_token_reserve == 150
    assert TaskBudget(max_tokens=10).retry_token_reserve == 1
    assert TaskBudget().retry_token_reserve is None


def test_task_budget_retry_ratio_round_trips() -> None:
    budget = TaskBudget(max_tokens=2_000, retry_token_ratio=0.15)
    assert TaskBudget.from_mapping(budget.to_dict()) == budget


def test_budget_ledger_tracks_main_and_retry_tokens_separately() -> None:
    ledger = BudgetLedger(TaskBudget(max_tokens=1_000, retry_token_ratio=0.12))
    assert ledger.retry_token_limit == 120
    assert ledger.retry_tokens_remaining() == 120
    assert ledger.remaining_task_budget().max_tokens == 880

    ledger.set_tokens(500)
    assert ledger.retry_tokens_remaining() == 120
    assert ledger.consume_retry_tokens(80) is True
    assert ledger.retry_tokens_remaining() == 40
    assert ledger.retry_tokens_used == 80
    assert ledger.consume_retry_tokens(41) is False
    assert ledger.retry_tokens_remaining() == 40

    unlimited = BudgetLedger(TaskBudget())
    assert unlimited.retry_tokens_remaining() is None
    assert unlimited.consume_retry_tokens(1_000_000) is True


def test_llm_call_budget_consumes_retry_tokens() -> None:
    budget = LLMCallBudget(
        call_id="call-1",
        attempts_remaining=2,
        retry_tokens_remaining=100,
    )
    consumed = budget.consume_attempt().consume_retry_tokens(60)
    assert consumed.attempts_remaining == 1
    assert consumed.retry_tokens_remaining == 40
    assert budget.consume_cost(0.0).retry_tokens_remaining == 100
    with pytest.raises(ValueError, match="retry token"):
        consumed.consume_retry_tokens(41)
    assert budget.to_dict()["retry_tokens_remaining"] == 100


def test_gateway_blocks_retry_when_retry_token_budget_is_exhausted() -> None:
    provider = _FlakyProvider([LLMHTTPError(503, "unavailable")])
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": provider},
        max_attempts_per_target=5,
        metrics=metrics,
    )
    call_budget = LLMCallBudget(
        call_id="call-no-retry-tokens",
        attempts_remaining=5,
        retry_tokens_remaining=1,
    )

    with pytest.raises(LLMGatewayBudgetExhausted, match="retry token budget"):
        asyncio.run(_drain(gateway, _context(call_budget=call_budget)))

    assert provider.calls == 1
    assert metrics.attempts[0].recovery_action == "fail"


def test_gateway_charges_retry_tokens_to_shared_turn_budget() -> None:
    provider = _FlakyProvider([
        LLMHTTPError(503, "unavailable"),
    ] * 20)
    ledger = BudgetLedger(TaskBudget(max_tokens=1_000, retry_token_ratio=0.12))
    initial_reserve = ledger.retry_tokens_remaining()
    assert initial_reserve == 120
    gateway = LLMGateway(
        {"primary": provider},
        max_attempts_per_target=20,
        max_total_attempts=20,
        sleep=lambda _delay: asyncio.sleep(0),
    )
    context = _context(
        budget=ledger.budget,
        metadata={"retry_token_budget": ledger},
    )

    with pytest.raises(LLMGatewayBudgetExhausted, match="retry token budget"):
        asyncio.run(_drain(gateway, context))

    assert 2 < provider.calls < 20
    assert ledger.retry_tokens_used > 0
    assert ledger.retry_tokens_remaining() is not None
    assert ledger.retry_tokens_remaining() < initial_reserve


def test_gateway_uses_budget_reserve_without_shared_ledger() -> None:
    provider = _FlakyProvider([
        LLMHTTPError(503, "unavailable"),
    ] * 20)
    gateway = LLMGateway(
        {"primary": provider},
        max_total_attempts=20,
        max_attempts_per_target=20,
        sleep=lambda _delay: asyncio.sleep(0),
    )
    context = _context(budget=TaskBudget(max_tokens=1_000, retry_token_ratio=0.10))

    with pytest.raises(LLMGatewayBudgetExhausted):
        asyncio.run(_drain(gateway, context))

    assert 1 < provider.calls < 20


def test_retry_count_is_hard_capped_at_ten_everywhere() -> None:
    from krelcode.contracts.delegation_primitives import DelegationRetryPolicy
    from krelcode.contracts.plan import PlanNode
    from krelcode.contracts.runtime_task import RuntimeRetryPolicy
    from krelcode.decision.llm.retry import MAX_RETRIES, RetryPolicy

    assert MAX_RETRIES == 10
    assert RetryPolicy(max_retries=99).max_retries == 10
    assert LLMCallBudget(
        call_id="cap", attempts_remaining=999).attempts_remaining == 11
    assert PlanNode(
        id="node", objective="x", max_attempts=99).max_attempts == 11
    assert RuntimeRetryPolicy(max_attempts=99).max_attempts == 11
    assert DelegationRetryPolicy(max_retries=99).max_retries == 10

    provider = _FlakyProvider([LLMHTTPError(503, "unavailable")] * 20)
    gateway = LLMGateway(
        {"primary": provider},
        max_total_attempts=99,
        max_attempts_per_target=99,
        sleep=lambda _delay: asyncio.sleep(0),
    )
    assert gateway.max_total_attempts == 11
    assert gateway.max_attempts_per_target == 11


def test_error_policy_moderation_and_json_parse_rules() -> None:
    from krelcode.core.errors import LLMError, LLMErrorKind
    from krelcode.decision.llm.error_policy import classify_llm_error
    from krelcode.decision.llm.streaming import LLMStreamProtocolError

    moderation = classify_llm_error(
        LLMHTTPError(400, "content policy violation: refused"))
    assert moderation.kind is LLMErrorKind.CONTENT_MODERATION
    assert moderation.retryable is False
    assert moderation.fallback_allowed is False
    assert moderation.terminal is True

    json_error = classify_llm_error(
        LLMError("[mock] SSE data 非法 JSON: {bad"))
    assert json_error.kind is LLMErrorKind.PROTOCOL_ERROR
    assert json_error.retryable is True
    assert json_error.fallback_allowed is True

    stream_json = classify_llm_error(
        LLMStreamProtocolError("json parse failed"))
    assert stream_json.kind is LLMErrorKind.PROTOCOL_ERROR
    assert stream_json.retryable is True

    committed = classify_llm_error(
        LLMError("malformed json response"), committed=True)
    assert committed.retryable is False
    assert committed.terminal is True


def test_retry_rule_matrix_matches_implementation() -> None:
    from krelcode.core.errors import LLMErrorKind, LLMHTTPError
    from krelcode.decision.llm.error_policy import (
        budget_exhausted,
        classify_llm_error,
    )

    timeout = classify_llm_error(TimeoutError("timed out"))
    assert timeout.kind is LLMErrorKind.NETWORK_UNKNOWN
    assert timeout.retryable is True

    rate_limit = classify_llm_error(
        LLMHTTPError(429, "rate limited", headers={"retry-after": "3"}))
    assert rate_limit.kind is LLMErrorKind.RATE_LIMITED
    assert rate_limit.retryable is True
    assert rate_limit.retry_after_seconds == 3.0

    unavailable = classify_llm_error(LLMHTTPError(503, "unavailable"))
    assert unavailable.kind is LLMErrorKind.SERVER_TRANSIENT
    assert unavailable.retryable is True
    assert unavailable.fallback_allowed is True

    auth = classify_llm_error(LLMHTTPError(401, "invalid api key"))
    assert auth.kind is LLMErrorKind.AUTH
    assert auth.retryable is False
    assert auth.terminal is True

    invalid = classify_llm_error(LLMHTTPError(400, "bad request"))
    assert invalid.kind is LLMErrorKind.INVALID_REQUEST
    assert invalid.retryable is False
    assert invalid.terminal is True

    budget = budget_exhausted("token budget exhausted")
    assert budget.kind is LLMErrorKind.BUDGET_EXHAUSTED
    assert budget.retryable is False
    assert budget.terminal is True
