"""RetryingProvider：LLMProvider 的透明重试装饰器。

策略：
- 先通过统一 error policy 分类，再只重试瞬态错误
- 不重试：401/403/400 等确定性错误、ConfigError（非 LLMError 家族）
- **已开始产出事件后绝不重试**：TextDelta 已被消费，重放会造成重复输出；
  好在 HTTP 层错误（最常见的瞬态故障）都发生在首个事件之前
- 指数退避 + full jitter：cap = base_delay * backoff^attempt，实际延迟为
  cap * U(0, 1)（随机源可注入，测试可零随机）；sleep 可注入（测试零等待）
- 被 LLMGateway 纳管时会剥离该包装，由 Gateway 统一持有重试预算
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable, Optional, Sequence, cast

from .base import (
    EvidenceChannel, LLMEvent, LLMProvider, PreparedLLMProvider,
    PreparedLLMRequest, ProviderCapabilities, StreamFinished, TextDelta,
    ToolSpec, supports_keyword_argument,
)
from krelcode.core.messages import Message
from .cache import (
    ResponseCache,
    prepared_request_cache_key,
    response_cache_key,
)
from .error_policy import classify_llm_error

RETRYABLE_STATUSES = frozenset({408, 409, 425, 429})
# 任何操作最多重试 10 次。
MAX_RETRIES = 10
# Retry-After 超过该值则放弃重试（让用户等 2 分钟以上不如快速失败）
RETRY_AFTER_HARD_CAP = 120.0


def full_jitter_delay(cap_seconds: float, sample: float) -> float:
    """Full jitter: uniform(0, cap) with an injectable uniform sample in [0, 1]."""
    cap = max(0.0, float(cap_seconds))
    fraction = min(1.0, max(0.0, float(sample)))
    return cap * fraction


def retry_after_jittered_delay(
    backoff_cap_seconds: float,
    retry_after_seconds: float | None,
    sample: float,
) -> float:
    """Respect Retry-After while desynchronizing concurrent agents.

    Using exactly ``Retry-After`` makes every rate-limited agent wake up at the
    same instant and stampede the provider again.  When Retry-After dominates
    the jittered backoff, add a bounded uniform spread after it; all callers
    still wait at least Retry-After, but no longer retry in lockstep.
    """
    base = full_jitter_delay(backoff_cap_seconds, sample)
    if retry_after_seconds is None:
        return base
    requested = max(0.0, float(retry_after_seconds))
    if base >= requested:
        return base
    spread = min(5.0, max(0.1, requested * 0.1))
    return requested + full_jitter_delay(spread, sample)


__all__ = [
    "MAX_RETRIES",
    "RETRYABLE_STATUSES",
    "RETRY_AFTER_HARD_CAP",
    "RetryPolicy",
    "RetryingProvider",
    "StaleCacheProvider",
    "full_jitter_delay",
    "is_retryable",
    "retry_after_jittered_delay",
]


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 2      # 额外重试次数（总尝试 = 1 + max_retries）
    base_delay: float = 1.0
    backoff: float = 2.0
    max_delay: float = 30.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "max_retries",
            min(MAX_RETRIES, max(0, int(self.max_retries))),
        )

    def delay_for(self, attempt: int) -> float:
        """attempt 从 0 计：第 1 次重试前 delay_for(0)=base，之后指数增长。"""
        return min(self.base_delay * (self.backoff ** attempt), self.max_delay)

    def jittered_delay_for(self, attempt: int, sample: float) -> float:
        """Apply full jitter to the exponential cap for one retry attempt."""
        return full_jitter_delay(self.delay_for(attempt), sample)


def is_retryable(error: BaseException) -> bool:
    return classify_llm_error(error).retryable


class RetryingProvider:
    """包装任意 LLMProvider，透明重试瞬态失败。"""

    def __init__(
        self,
        inner: LLMProvider,
        policy: Optional[RetryPolicy] = None,
        sleep: Optional[Callable[[float], Awaitable[None]]] = None,
        on_retry: Optional[Callable[[int, float, BaseException], None]] = None,
        jitter: Optional[Callable[[], float]] = None,
    ) -> None:
        self._inner = inner
        self._policy = policy or RetryPolicy()
        self._sleep = sleep or asyncio.sleep
        self._on_retry = on_retry
        self._jitter = jitter or random.random
        self.retry_count = 0  # 进程内累计（观测/测试用）
        # These are immutable provider identity values in practice. Keep them
        # as writable protocol attributes so immutable/retry providers share the
        # same structural contract.
        self.name = inner.name
        self.model = str(getattr(inner, "model", "?"))
        self.capabilities = inner.capabilities

    @property
    def inner(self) -> LLMProvider:
        return self._inner

    @property
    def retry_policy(self) -> RetryPolicy:
        return self._policy

    def without_retries(self) -> LLMProvider:
        """Return the delegate for Gateway-owned retry and fallback."""
        return self._inner

    @property
    def api_key(self) -> object:
        """透明暴露 inner 的 key：装饰器不应让脱敏层看不到真实凭据。"""
        return getattr(self._inner, "api_key", None)

    @property
    def supports_prepared_requests(self) -> bool:
        return (
            callable(getattr(self._inner, "prepare_request", None))
            and callable(getattr(self._inner, "stream_prepared", None))
        )

    def __getattr__(self, name: str) -> object:
        """透明代理其余 provider 属性（base_url/generation/max_tokens 等）。

        仅在正常属性查找失败时调用。下划线属性不代理，既避免 __init__
        期间的递归，也不泄露装饰器自身状态。
        """
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    def prepare_request(
        self,
        messages: Sequence[Message],
        tools: Optional[Sequence[ToolSpec]] = None,
        *,
        evidence: Optional[EvidenceChannel] = None,
    ) -> PreparedLLMRequest:
        if not self.supports_prepared_requests:
            raise TypeError(f"provider {self.name} 不支持 prepared requests")
        provider = cast(PreparedLLMProvider, self._inner)
        if (
            evidence is not None
            and supports_keyword_argument(provider.prepare_request, "evidence")
        ):
            return provider.prepare_request(
                messages, tools, evidence=evidence)
        return provider.prepare_request(messages, tools)

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Optional[Sequence[ToolSpec]] = None,
        *,
        evidence: Optional[EvidenceChannel] = None,
    ) -> AsyncIterator[LLMEvent]:
        if self.supports_prepared_requests:
            prepared = self.prepare_request(messages, tools, evidence=evidence)
            async for event in self.stream_prepared(prepared):
                yield event
            return
        if (
            evidence is not None
            and supports_keyword_argument(self._inner.stream, "evidence")
        ):
            open_stream = lambda: self._inner.stream(
                messages, tools, evidence=evidence)
        else:
            open_stream = lambda: self._inner.stream(messages, tools)
        async for event in self._stream_with_retry(open_stream):
            yield event

    async def stream_prepared(
        self,
        prepared: PreparedLLMRequest,
    ) -> AsyncIterator[LLMEvent]:
        if not self.supports_prepared_requests:
            raise TypeError(f"provider {self.name} 不支持 prepared requests")
        provider = cast(PreparedLLMProvider, self._inner)
        async for event in self._stream_with_retry(
            lambda: provider.stream_prepared(prepared)
        ):
            yield event

    async def _stream_with_retry(
        self,
        open_stream: Callable[[], AsyncIterator[LLMEvent]],
    ) -> AsyncIterator[LLMEvent]:
        attempt = 0
        emitted = False
        while True:
            try:
                async for event in open_stream():
                    emitted = True
                    yield event
                return
            except Exception as e:  # noqa: BLE001 —— 按策略分类处理
                retryable = (
                    not emitted
                    and attempt < self._policy.max_retries
                    and is_retryable(e)
                )
                if not retryable:
                    raise
                retry_after = getattr(e, "retry_after", None)
                if retry_after is not None and retry_after > RETRY_AFTER_HARD_CAP:
                    raise   # 服务器要求等待过久，快速失败
                delay = retry_after_jittered_delay(
                    self._policy.delay_for(attempt),
                    retry_after,
                    self._jitter(),
                )
                attempt += 1
                self.retry_count += 1
                if self._on_retry is not None:
                    self._on_retry(attempt, delay, e)
                await self._sleep(delay)


class StaleCacheProvider:
    """L4 fallback: return a marked stale cached answer when all providers fail."""

    def __init__(
        self,
        inner: LLMProvider,
        cache: Optional[ResponseCache] = None,
        *,
        fresh_hits: bool = False,
    ) -> None:
        self._inner = inner
        self._cache = cache or ResponseCache()
        self._fresh_hits = bool(fresh_hits)
        self._fallback_enabled = True
        self.name = inner.name
        self.model = str(getattr(inner, "model", "?"))
        self.capabilities = inner.capabilities

    @property
    def inner(self) -> LLMProvider:
        return self._inner

    @property
    def response_cache(self) -> ResponseCache:
        return self._cache

    @property
    def fallback_enabled(self) -> bool:
        return self._fallback_enabled

    def set_fallback_enabled(self, enabled: bool) -> None:
        self._fallback_enabled = bool(enabled)

    @property
    def supports_prepared_requests(self) -> bool:
        return (
            callable(getattr(self._inner, "prepare_request", None))
            and callable(getattr(self._inner, "stream_prepared", None))
        )

    def __getattr__(self, name: str) -> object:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    def prepare_request(
        self,
        messages: Sequence[Message],
        tools: Optional[Sequence[ToolSpec]] = None,
        *,
        evidence: Optional[EvidenceChannel] = None,
    ) -> PreparedLLMRequest:
        if not self.supports_prepared_requests:
            raise TypeError(f"provider {self.name} 不支持 prepared requests")
        provider = cast(PreparedLLMProvider, self._inner)
        if (
            evidence is not None
            and supports_keyword_argument(provider.prepare_request, "evidence")
        ):
            return provider.prepare_request(messages, tools, evidence=evidence)
        return provider.prepare_request(messages, tools)

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Optional[Sequence[ToolSpec]] = None,
        *,
        evidence: Optional[EvidenceChannel] = None,
    ) -> AsyncIterator[LLMEvent]:
        cacheable = not tools
        key = response_cache_key(
            provider=self.name,
            model=self.model,
            messages=messages,
            tools=tools,
        )
        if (
            evidence is not None
            and supports_keyword_argument(self._inner.stream, "evidence")
        ):
            open_stream = lambda: self._inner.stream(
                messages, tools, evidence=evidence)
        else:
            open_stream = lambda: self._inner.stream(messages, tools)
        async for event in self._stream_with_cache(
            key, open_stream, cacheable=cacheable
        ):
            yield event

    async def stream_prepared(
        self,
        prepared: PreparedLLMRequest,
    ) -> AsyncIterator[LLMEvent]:
        if not self.supports_prepared_requests:
            raise TypeError(f"provider {self.name} 不支持 prepared requests")
        provider = cast(PreparedLLMProvider, self._inner)
        key = prepared_request_cache_key(
            provider=self.name,
            model=self.model,
            payload_digest=prepared.payload_digest,
        )
        async for event in self._stream_with_cache(
            key,
            lambda: provider.stream_prepared(prepared),
            cacheable=True,
        ):
            yield event

    async def _stream_with_cache(
        self,
        key: str,
        open_stream: Callable[[], AsyncIterator[LLMEvent]],
        *,
        cacheable: bool,
    ) -> AsyncIterator[LLMEvent]:
        if cacheable and self._fresh_hits:
            cached = self._cache.get(key)
            if cached is not None:
                yield TextDelta(cached.content)
                yield StreamFinished(
                    message=Message.assistant(cached.content),
                    finish_reason="stop",
                    usage={},
                )
                return
        lock = self._cache.inflight_lock(key) if cacheable else None
        waited = bool(lock is not None and lock.locked())
        if lock is None:
            async for event in self._stream_uncached(
                key, open_stream, cacheable=cacheable,
            ):
                yield event
            return
        async with lock:
            if waited:
                cached = self._cache.get(key)
                if cached is not None:
                    yield TextDelta(cached.content)
                    yield StreamFinished(
                        message=Message.assistant(cached.content),
                        finish_reason="stop",
                        usage={},
                    )
                    return
            async for event in self._stream_uncached(
                key, open_stream, cacheable=cacheable,
            ):
                yield event

    async def _stream_uncached(
        self,
        key: str,
        open_stream: Callable[[], AsyncIterator[LLMEvent]],
        *,
        cacheable: bool,
    ) -> AsyncIterator[LLMEvent]:
        emitted = False
        try:
            async for event in open_stream():
                emitted = True
                if isinstance(event, StreamFinished):
                    message = event.message
                    if (
                        cacheable
                        and not message.tool_calls
                        and str(message.content or "").strip()
                    ):
                        self._cache.put(
                            key,
                            str(message.content or ""),
                            provider=self.name,
                            model=self.model,
                        )
                yield event
            return
        except Exception:
            if emitted or not self._fallback_enabled:
                raise
            cached = self._cache.get(key)
            if cached is None:
                raise
            stale_text = (
                "[降级缓存结果 · 此结果可能已过期]\n"
                + cached.content
            )
            yield TextDelta(stale_text)
            yield StreamFinished(
                message=Message.assistant(stale_text),
                finish_reason="stop",
                usage={},
            )


__all__ = [
    "RetryPolicy",
    "RetryingProvider",
    "StaleCacheProvider",
    "full_jitter_delay",
    "is_retryable",
]
