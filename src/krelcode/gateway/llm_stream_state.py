"""Typed state shared by LLM stream attempt helpers."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import AsyncIterator, Optional, Protocol, runtime_checkable

from krelcode.contracts.gateway_decision import GatewayDecision
from krelcode.contracts.gateway_request import (
    GatewayContext,
    LLMGatewayRequest,
)
from krelcode.contracts.gateway_routing import (
    EndpointRouteDecision,
    ModelRouteCandidate,
    ModelRouteDecision,
)
from krelcode.core.errors import LLMRecoveryDecision
from krelcode.llm.base import (
    LLMEvent,
    LLMProvider,
    PreparedLLMRequest,
)
from krelcode.llm.streaming import (
    ContentAccumulator,
    StreamRetentionStats,
)


@dataclass(frozen=True)
class AttemptRouting:
    candidate: ModelRouteCandidate
    endpoint: EndpointRouteDecision


@runtime_checkable
class PreparedStreamProvider(Protocol):
    def stream_prepared(
        self,
        prepared: PreparedLLMRequest,
    ) -> AsyncIterator[LLMEvent]: ...


@dataclass(frozen=True)
class StreamExecution:
    request: LLMGatewayRequest
    reservation_id: str
    audit_decision: GatewayDecision
    candidate_names: Callable[[], Sequence[str]]
    initial_provider: str
    initial_model: str
    model_route: Optional[ModelRouteDecision]
    open_stream: Callable[[str, LLMProvider], AsyncIterator[LLMEvent]]
    prepared: Optional[PreparedLLMRequest] = None
    error_label: str = "LLM"


@dataclass(kw_only=True)
class StreamTotals:
    request: LLMGatewayRequest
    started_at: float
    response_headers_at: float = 0.0
    first_byte_at: float = 0.0
    first_generation_at: float = 0.0
    normal_finished_at: float = 0.0
    termination: str = ""
    retention: StreamRetentionStats
    budget_guarantee: str = ""
    budget_after: str = ""
    max_billable_tokens: int = 0
    max_billable_cost_usd: float = 0.0
    overage_tokens: int = 0
    overage_cost_usd: float = 0.0
    unknown_hold: bool = False
    last_event_at: float = 0.0
    first_event_at: float = 0.0
    first_token_at: float = 0.0
    max_idle_ms: float = 0.0
    emitted_any: bool = False
    fallback_count: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    observed_provider: str = ""
    observed_model: str = ""
    outcome: str = "error"
    error_type: str = ""
    request_reservation_id: str = ""
    attempt_reservation_id: str = ""
    attempt_ids: list[str] = field(default_factory=list)
    usage_source: str = "missing"

    @property
    def context(self) -> GatewayContext:
        return self.request.context


@dataclass(kw_only=True)
class AttemptState:
    provider_name: str
    provider: LLMProvider
    index: int
    attempt_id: str
    routing: AttemptRouting
    reservation_id: str = ""
    budget_guarantee: str = ""
    budget_after: str = ""
    max_billable_tokens: int = 0
    max_billable_cost_usd: float = 0.0
    price_version: str = ""
    call_id: str = ""
    attempts_remaining: int = 0
    cost_remaining_usd: Optional[float] = None
    deadline_at: Optional[float] = None
    overage_tokens: int = 0
    overage_cost_usd: float = 0.0
    unknown_hold: bool = False
    actual_cost_usd: float = 0.0
    cache_tokens: dict[str, int] = field(default_factory=dict)
    cache_requested_mode: str = ""
    cache_effective_mode: str = ""
    cache_fallback: bool = False
    emitted: bool = False
    started_at: float = 0.0
    first_event_at: float = 0.0
    first_token_at: float = 0.0
    max_idle_ms: float = 0.0
    usage: dict[str, int] = field(default_factory=dict)
    saw_finished: bool = False
    outcome: str = "error"
    error_type: str = ""
    error_kind: str = ""
    recovery_action: str = ""
    execution_uncertain: bool = False
    usage_source: str = "missing"
    settlement_status: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    response_headers_at: float = 0.0
    first_byte_at: float = 0.0
    first_generation_at: float = 0.0
    normal_finished_at: float = 0.0
    provider_request_id: str = ""
    upstream_http_status: int = 0
    termination: str = ""
    result_digest: str = ""
    retention: StreamRetentionStats
    observed_retention: Optional[ContentAccumulator] = None
    recovery: Optional[LLMRecoveryDecision] = None


__all__ = [
    "AttemptRouting",
    "AttemptState",
    "PreparedStreamProvider",
    "StreamExecution",
    "StreamTotals",
]
