"""Retry, recovery and provider-health decisions for the LLM gateway."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

import asyncio
import time
from typing import (
    Awaitable, Callable, Mapping, Optional, Protocol, Sequence, cast,
)

from krelcode.contracts.gateway_reliability import (
    BATCH_TERMINAL_JOB_STATUSES,
    BatchItemOutcome,
    BatchItemStatus,
    BatchJobHandle,
    BatchJobState,
    BatchJobStatus,
    BatchRequestItem,
    GatewayRecoveryEvent,
    GatewayRecoveryEventKind,
    LLMCallBudget,
)
from krelcode.core.errors import (
    LLMErrorClassification,
    LLMErrorKind,
    LLMRecoveryAction,
    LLMRecoveryDecision,
)
from krelcode.contracts.gateway_decision import GatewayDecision, GatewayLayer
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.gateway_request import GatewayContext, LLMGatewayRequest
from krelcode.decision.llm.base import LLMProvider
from krelcode.decision.llm.cache import (
    BatchJobError,
    BatchJobTimeout,
    InMemoryBatchJobStore,
    JsonBatchJobStore,
    ResponseCache,
    response_cache_key,
)
from krelcode.decision.llm.error_policy import budget_exhausted as _budget_exhausted
from krelcode.decision.llm.retry import retry_after_jittered_delay
from krelcode.decision.llm.streaming import StreamRetentionStats
from .llm_errors import LLMGatewayBudgetExhausted


class BatchCapableProvider(Protocol):
    model: str

    async def submit_batch(
        self, items: Sequence[BatchRequestItem],
    ) -> BatchJobHandle: ...

    async def poll_batch(self, job_id: str) -> BatchJobHandle: ...

    async def fetch_batch_results(
        self,
        job_id: str,
        item_ids: Sequence[str] = (),
    ) -> Sequence[BatchItemOutcome]: ...


def _status_value(value: BatchJobStatus | str) -> str:
    return value.value if isinstance(value, BatchJobStatus) else str(value)


class OfflineBatchRunner:
    """Provider-native batch lane for non-realtime, pure background requests.

    Providers expose ``submit_batch`` / ``poll_batch`` /
    ``fetch_batch_results``; items are never concatenated into one prompt.
    Exact duplicates reuse the shared response cache, and each item keeps its
    own id, accounting metadata and independent failure state.
    """

    def __init__(
        self,
        providers: Mapping[str, LLMProvider],
        *,
        store: Optional[object] = None,
        cache: Optional[ResponseCache] = None,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], Awaitable[None]]] = None,
        min_deadline_seconds: float = 60.0,
    ) -> None:
        self._providers = dict(providers)
        self._store = store or InMemoryBatchJobStore()
        self._cache = cache or ResponseCache()
        self._clock = clock or time.time
        self._sleep = sleep or asyncio.sleep
        self._min_deadline_seconds = max(
            0.0, float(min_deadline_seconds))
        self._cache_job_seq = 0

    @staticmethod
    def supports_batch(provider: LLMProvider) -> bool:
        return all(callable(getattr(provider, name, None)) for name in (
            "submit_batch", "poll_batch", "fetch_batch_results"))

    def pending_jobs(self) -> tuple[BatchJobState, ...]:
        lister = getattr(self._store, "list_pending", None)
        return tuple(lister()) if callable(lister) else ()

    def _provider(self, provider_name: str) -> BatchCapableProvider:
        name = str(provider_name or "").strip()
        provider = self._providers.get(name)
        if provider is None:
            raise BatchJobError(f"未知 batch provider: {name or '(empty)'}")
        if not self.supports_batch(provider):
            raise BatchJobError(
                f"provider {name} 不支持 provider-native batch API")
        return cast(BatchCapableProvider, provider)

    def _validate_items(self, items: Sequence[BatchRequestItem]) -> None:
        if not items:
            raise BatchJobError("离线 batch 至少需要一个 item")
        seen: set[str] = set()
        now = self._clock()
        for item in items:
            if not isinstance(item, BatchRequestItem):
                raise BatchJobError("batch item 类型非法")
            if item.tools:
                raise BatchJobError(
                    f"离线 batch 不允许 tools: {item.custom_id}")
            if item.custom_id in seen:
                raise BatchJobError(
                    f"batch custom_id 重复: {item.custom_id}")
            if not item.is_background:
                raise BatchJobError(
                    "离线 batch 仅接受后台/低优先级请求，"
                    f"拒绝前台交互 item: {item.custom_id}")
            if (
                item.deadline_at is not None
                and item.deadline_at - now < self._min_deadline_seconds
            ):
                raise BatchJobError(
                    f"batch item deadline 过近，拒绝延迟调度: {item.custom_id}")
            seen.add(item.custom_id)

    @staticmethod
    def _item_key(
        provider_name: str,
        provider: object,
        item: BatchRequestItem,
    ) -> str:
        return response_cache_key(
            provider=provider_name,
            model=str(getattr(provider, "model", "") or ""),
            messages=item.messages,
            tools=None,
        )

    def _save_success(self, state: BatchJobState, item: BatchItemOutcome) -> None:
        if item.status is not BatchItemStatus.SUCCEEDED:
            return
        keys = state.metadata.get("item_keys")
        if not isinstance(keys, Mapping):
            return
        key = keys.get(item.custom_id)
        if not isinstance(key, str) or not key:
            return
        self._cache.put(
            key, item.content,
            provider=state.provider,
            model=str(state.metadata.get("model") or ""),
        )

    @staticmethod
    def _outcome_map(
        state: BatchJobState,
        raw_items: Sequence[BatchItemOutcome],
    ) -> dict[str, BatchItemOutcome]:
        by_id = {
            item.custom_id: item for item in raw_items
            if isinstance(item, BatchItemOutcome)
        }
        cached = state.metadata.get("cached_outcomes")
        if isinstance(cached, Mapping):
            for custom_id, raw in cached.items():
                if isinstance(raw, Mapping) and str(custom_id) not in by_id:
                    by_id[str(custom_id)] = BatchItemOutcome.from_dict(raw)
        duplicate_map = state.metadata.get("duplicate_map")
        if isinstance(duplicate_map, Mapping):
            for canonical, duplicates in duplicate_map.items():
                source = by_id.get(str(canonical))
                if source is None or not isinstance(duplicates, (list, tuple)):
                    continue
                for duplicate_id in duplicates:
                    duplicate_id = str(duplicate_id)
                    if duplicate_id in by_id:
                        continue
                    meta = dict(source.metadata)
                    meta["duplicate_of"] = str(canonical)
                    by_id[duplicate_id] = BatchItemOutcome(
                        custom_id=duplicate_id,
                        status=source.status,
                        content=source.content,
                        usage=source.usage,
                        error=source.error,
                        finish_reason=source.finish_reason,
                        metadata=meta,
                    )
        return by_id

    def _ordered_outcomes(
        self,
        state: BatchJobState,
        raw_items: Sequence[BatchItemOutcome],
    ) -> tuple[BatchItemOutcome, ...]:
        by_id = self._outcome_map(state, raw_items)
        raw_ids = state.metadata.get("all_item_ids")
        if not isinstance(raw_ids, (list, tuple)):
            raw_ids = state.metadata.get("item_ids")
        item_ids = (
            tuple(str(item) for item in raw_ids)
            if isinstance(raw_ids, (list, tuple)) else ()
        )
        if not item_ids:
            item_ids = tuple(sorted(by_id))
        error_text = state.error or "batch item missing"
        outcomes: list[BatchItemOutcome] = []
        for custom_id in item_ids:
            outcome = by_id.get(custom_id)
            if outcome is None:
                outcome = BatchItemOutcome(
                    custom_id=custom_id,
                    status=BatchItemStatus.FAILED,
                    error=error_text,
                )
            else:
                self._save_success(state, outcome)
            outcomes.append(outcome)
        return tuple(outcomes)

    @staticmethod
    def _derive_status(
        status: BatchJobStatus,
        items: Sequence[BatchItemOutcome],
    ) -> BatchJobStatus:
        if status is not BatchJobStatus.COMPLETED or not items:
            return status
        successes = sum(
            1 for item in items
            if item.status is BatchItemStatus.SUCCEEDED)
        if successes == len(items):
            return BatchJobStatus.COMPLETED
        return (
            BatchJobStatus.PARTIAL if successes > 0
            else BatchJobStatus.FAILED
        )

    async def submit(
        self,
        provider_name: str,
        items: Sequence[BatchRequestItem],
        *,
        metadata: Optional[Mapping[str, object]] = None,
    ) -> BatchJobState:
        self._validate_items(items)
        provider = self._provider(provider_name)
        handle = await provider.submit_batch(items)
        meta = dict(handle.metadata)
        meta.update(dict(metadata or {}))
        unique_ids = [item.custom_id for item in items]
        meta["item_ids"] = unique_ids
        meta.setdefault("all_item_ids", list(unique_ids))
        meta.setdefault("item_keys", {
            item.custom_id: self._item_key(provider_name, provider, item)
            for item in items
        })
        meta.setdefault("model", str(getattr(provider, "model", "") or ""))
        state = BatchJobState(
            job_id=handle.job_id,
            provider=str(provider_name or "").strip(),
            status=handle.status,
            items=(),
            submitted_at=handle.submitted_at or self._clock(),
            completed_at=handle.completed_at,
            metadata=meta,
        )
        saver = getattr(self._store, "save", None)
        if callable(saver):
            saver(state)
        return state

    async def poll(
        self,
        job_id: str,
        *,
        fetch_results: bool = True,
    ) -> BatchJobState:
        loader = getattr(self._store, "load", None)
        state = loader(job_id) if callable(loader) else None
        if not isinstance(state, BatchJobState):
            raise BatchJobError(f"未知 batch job: {job_id}")
        provider = self._provider(state.provider)
        handle = await provider.poll_batch(state.job_id)
        meta = dict(state.metadata)
        meta.update(handle.metadata)
        status = BatchJobStatus(handle.status)
        items = state.items
        error = str(meta.get("error") or state.error or "")
        if status in BATCH_TERMINAL_JOB_STATUSES and fetch_results:
            raw_items: Sequence[BatchItemOutcome] = ()
            raw_ids = meta.get("item_ids")
            item_ids = (
                tuple(str(item) for item in raw_ids)
                if isinstance(raw_ids, (list, tuple)) else ()
            )
            if status in (
                BatchJobStatus.COMPLETED, BatchJobStatus.PARTIAL,
            ):
                raw_items = await provider.fetch_batch_results(
                    state.job_id, item_ids)
            elif not items:
                item_status = (
                    BatchItemStatus.EXPIRED
                    if status is BatchJobStatus.EXPIRED
                    else BatchItemStatus.CANCELLED
                    if status is BatchJobStatus.CANCELLED
                    else BatchItemStatus.FAILED
                )
                raw_items = tuple(
                    BatchItemOutcome(
                        custom_id=custom_id,
                        status=item_status,
                        error=error or _status_value(status),
                    )
                    for custom_id in item_ids
                )
            intermediate = BatchJobState(
                job_id=state.job_id,
                provider=state.provider,
                status=status,
                items=items,
                submitted_at=state.submitted_at,
                completed_at=handle.completed_at,
                error=error,
                metadata=meta,
            )
            items = self._ordered_outcomes(intermediate, raw_items)
            status = self._derive_status(status, items)
        completed_at = handle.completed_at
        if status in BATCH_TERMINAL_JOB_STATUSES and completed_at is None:
            completed_at = self._clock()
        updated = BatchJobState(
            job_id=state.job_id,
            provider=state.provider,
            status=status,
            items=items,
            submitted_at=state.submitted_at,
            completed_at=completed_at,
            error=error,
            metadata=meta,
        )
        saver = getattr(self._store, "save", None)
        if callable(saver):
            saver(updated)
        return updated

    async def wait(
        self,
        job_id: str,
        *,
        poll_interval: float = 5.0,
        timeout: float = 3600.0,
    ) -> BatchJobState:
        deadline = self._clock() + max(0.0, float(timeout))
        interval = max(0.05, float(poll_interval))
        while True:
            state = await self.poll(job_id)
            if state.terminal:
                return state
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise BatchJobTimeout(
                    f"batch job {job_id} 在 {timeout:g}s 内未完成"
                    f"（status={_status_value(state.status)}）")
            await self._sleep(min(interval, remaining))

    async def run(
        self,
        provider_name: str,
        items: Sequence[BatchRequestItem],
        *,
        metadata: Optional[Mapping[str, object]] = None,
        poll_interval: float = 5.0,
        timeout: float = 3600.0,
    ) -> BatchJobState:
        self._validate_items(items)
        provider = self._provider(provider_name)
        keys = {
            item.custom_id: self._item_key(provider_name, provider, item)
            for item in items
        }
        cached_outcomes: dict[str, BatchItemOutcome] = {}
        pending: list[BatchRequestItem] = []
        for item in items:
            cached = self._cache.get(keys[item.custom_id])
            if cached is not None:
                cached_outcomes[item.custom_id] = BatchItemOutcome(
                    custom_id=item.custom_id,
                    status=BatchItemStatus.SUCCEEDED,
                    content=cached.content,
                    finish_reason="cached",
                    metadata={"cache_hit": True},
                )
            else:
                pending.append(item)
        if not pending:
            self._cache_job_seq += 1
            now = self._clock()
            return BatchJobState(
                job_id=f"cache-{self._cache_job_seq}",
                provider=str(provider_name or "").strip(),
                status=BatchJobStatus.COMPLETED,
                items=tuple(
                    cached_outcomes[item.custom_id] for item in items),
                submitted_at=now,
                completed_at=now,
                metadata={
                    **dict(metadata or {}),
                    "cache_hit": True,
                    "all_item_ids": [item.custom_id for item in items],
                    "item_keys": keys,
                },
            )
        unique: list[BatchRequestItem] = []
        canonical_by_key: dict[str, str] = {}
        duplicate_map: dict[str, list[str]] = {}
        for item in pending:
            key = keys[item.custom_id]
            canonical = canonical_by_key.get(key)
            if canonical is None:
                canonical_by_key[key] = item.custom_id
                unique.append(item)
            else:
                duplicate_map.setdefault(canonical, []).append(
                    item.custom_id)
        meta = dict(metadata or {})
        meta.update({
            "all_item_ids": [item.custom_id for item in items],
            "item_keys": keys,
            "duplicate_map": duplicate_map,
            "cached_outcomes": {
                custom_id: outcome.to_dict()
                for custom_id, outcome in cached_outcomes.items()
            },
        })
        state = await self.submit(provider_name, unique, metadata=meta)
        return await self.wait(
            state.job_id,
            poll_interval=poll_interval,
            timeout=timeout,
        )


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


        def offline_batch_runner(
            self,
            *,
            cache: Optional[ResponseCache] = None,
            store: Optional[object] = None,
        ) -> OfflineBatchRunner:
            """Return the shared provider-native offline batch runner."""
            runner = getattr(self, "_offline_batch_runner", None)
            if not isinstance(runner, OfflineBatchRunner):
                runner = OfflineBatchRunner(
                    self.providers,
                    cache=cache,
                    store=store,
                    clock=self._now,
                )
                self._offline_batch_runner = runner
            return runner


        def _now(self) -> float:
            value = self._clock()
            return float(value)


__all__ = [
    "BatchCapableProvider",
    "BatchJobError",
    "BatchJobTimeout",
    "InMemoryBatchJobStore",
    "JsonBatchJobStore",
    "OfflineBatchRunner",
]
