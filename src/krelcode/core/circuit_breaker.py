"""通用熔断器原语：线程安全的 CLOSED / OPEN / HALF_OPEN 状态机。

设计目标：
* 与具体调用方解耦：按 key（如 provider、endpoint、tool id）维护独立熔断状态；
* 标准三态：连续失败/失败率触发 OPEN，冷却后进入 HALF_OPEN 探测，
  探测成功达到阈值回到 CLOSED，探测失败立即重新 OPEN；
* 既支持显式 ``try_acquire`` + ``record_success/record_failure``，
  也提供 ``guard`` 上下文管理器与被动 ``is_available`` 查询；
* 状态仅保存在进程内，时钟可注入以便测试；不含任何上层依赖。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from .errors import KrelcodeError

__all__ = [
    "CircuitBreaker",
    "CircuitBreakerConfig",
    "CircuitBreakerSnapshot",
    "CircuitOpenError",
    "CircuitState",
]


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True)
class CircuitBreakerConfig:
    """熔断阈值配置；非法数值会被收敛到安全边界而不是静默失效。"""

    failure_threshold: int = 3
    recovery_timeout: float = 30.0
    recovery_backoff: float = 2.0
    max_recovery_timeout: float = 300.0
    flap_window_seconds: float = 60.0
    success_threshold: int = 2
    half_open_max_calls: int = 1
    latency_threshold_ms: float = 0.0
    failure_rate_threshold: float = 0.0
    window_size: int = 20
    minimum_calls: int = 5

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "failure_threshold", max(1, int(self.failure_threshold)))
        object.__setattr__(
            self, "recovery_timeout", max(0.0, float(self.recovery_timeout)))
        object.__setattr__(
            self, "recovery_backoff",
            max(1.0, float(self.recovery_backoff)))
        object.__setattr__(
            self, "max_recovery_timeout",
            max(self.recovery_timeout, float(self.max_recovery_timeout)))
        object.__setattr__(
            self, "flap_window_seconds",
            max(0.0, float(self.flap_window_seconds)))
        object.__setattr__(
            self, "success_threshold", max(1, int(self.success_threshold)))
        object.__setattr__(
            self, "half_open_max_calls",
            max(1, int(self.half_open_max_calls)))
        object.__setattr__(
            self, "latency_threshold_ms",
            max(0.0, float(self.latency_threshold_ms)))
        rate = max(0.0, float(self.failure_rate_threshold))
        object.__setattr__(self, "failure_rate_threshold", min(1.0, rate))
        object.__setattr__(
            self, "window_size", max(0, int(self.window_size)))
        object.__setattr__(
            self, "minimum_calls", max(1, int(self.minimum_calls)))

    @property
    def cooldown_seconds(self) -> float:
        """Alias matching gateway/provider-health terminology."""
        return self.recovery_timeout


@dataclass(frozen=True)
class CircuitBreakerSnapshot:
    key: str
    state: CircuitState
    consecutive_failures: int = 0
    attempts: int = 0
    successes: int = 0
    failures: int = 0
    total_latency_ms: float = 0.0
    opened_at: float = 0.0
    open_until: float = 0.0
    retry_after_seconds: float = 0.0
    effective_recovery_timeout: float = 0.0
    consecutive_opens: int = 0
    half_open_in_flight: int = 0
    half_open_successes: int = 0
    last_observed_at: float = 0.0
    window_attempts: int = 0
    window_failures: int = 0


    def to_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "state": CircuitState(self.state).value,
            "consecutive_failures": self.consecutive_failures,
            "attempts": self.attempts,
            "successes": self.successes,
            "failures": self.failures,
            "total_latency_ms": self.total_latency_ms,
            "opened_at": self.opened_at,
            "open_until": self.open_until,
            "retry_after_seconds": self.retry_after_seconds,
            "effective_recovery_timeout": self.effective_recovery_timeout,
            "consecutive_opens": self.consecutive_opens,
            "half_open_in_flight": self.half_open_in_flight,
            "half_open_successes": self.half_open_successes,
            "last_observed_at": self.last_observed_at,
            "window_attempts": self.window_attempts,
            "window_failures": self.window_failures,
        }


@dataclass
class _BreakerState:
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    attempts: int = 0
    successes: int = 0
    failures: int = 0
    total_latency_ms: float = 0.0
    opened_at: float = 0.0
    open_until: float = 0.0
    closed_at: float = 0.0
    consecutive_opens: int = 0
    effective_recovery_timeout: float = 0.0
    half_open_in_flight: int = 0
    half_open_successes: int = 0
    last_observed_at: float = 0.0
    window: deque[bool] = field(default_factory=deque)


class CircuitOpenError(KrelcodeError):
    """调用在熔断 OPEN 状态被快速拒绝。"""

    def __init__(
        self,
        key: str,
        *,
        state: CircuitState = CircuitState.OPEN,
        retry_after_seconds: float = 0.0,
    ) -> None:
        self.key = str(key or "").strip()
        self.state = state
        self.retry_after_seconds = max(0.0, float(retry_after_seconds))
        label = self.key or "<default>"
        super().__init__(
            f"circuit breaker {state.value} for {label}"
            f" (retry after {self.retry_after_seconds:g}s)")


class CircuitBreaker:
    """按 key 隔离的通用熔断器（进程内、线程安全）。"""

    def __init__(
        self,
        config: CircuitBreakerConfig | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config or CircuitBreakerConfig()
        self.failure_threshold = self.config.failure_threshold
        self.recovery_timeout = self.config.recovery_timeout
        self.latency_threshold_ms = self.config.latency_threshold_ms
        self._clock: Callable[[], float] = clock or time.monotonic
        self._states: dict[str, _BreakerState] = {}
        self._lock = threading.RLock()

    # -- 查询 / 准入 -------------------------------------------------------
    def state(self, key: str = "") -> CircuitState:
        name = _key(key)
        with self._lock:
            state = self._state_locked(name)
            self._refresh_locked(state, self._now())
            return state.state

    def is_available(self, key: str = "") -> bool:
        """被动查询：不占用 HALF_OPEN 探测名额，供候选过滤使用。"""
        name = _key(key)
        with self._lock:
            state = self._state_locked(name)
            self._refresh_locked(state, self._now())
            if state.state is CircuitState.OPEN:
                return False
            if (
                state.state is CircuitState.HALF_OPEN
                and state.half_open_in_flight
                >= self.config.half_open_max_calls
            ):
                return False
            return True

    def try_acquire(self, key: str = "") -> bool:
        """占用一次调用准入；HALF_OPEN 下同时受并发探测上限约束。"""
        name = _key(key)
        with self._lock:
            state = self._state_locked(name)
            self._refresh_locked(state, self._now())
            if state.state is CircuitState.OPEN:
                return False
            if state.state is CircuitState.HALF_OPEN:
                if state.half_open_in_flight >= self.config.half_open_max_calls:
                    return False
                state.half_open_in_flight += 1
            return True

    def release(self, key: str = "") -> None:
        """归还 try_acquire 占用的 HALF_OPEN 探测名额（不记录结果）。"""
        name = _key(key)
        with self._lock:
            state = self._states.get(name)
            if state is None:
                return
            if (
                state.state is CircuitState.HALF_OPEN
                and state.half_open_in_flight > 0
            ):
                state.half_open_in_flight -= 1

    def snapshot(self, key: str = "") -> CircuitBreakerSnapshot:
        name = _key(key)
        with self._lock:
            state = self._state_locked(name)
            now = self._now()
            self._refresh_locked(state, now)
            remaining = (
                max(0.0, state.open_until - now)
                if state.state is CircuitState.OPEN
                else 0.0
            )
            window_failures = sum(1 for item in state.window if item)
            return CircuitBreakerSnapshot(
                key=name,
                state=state.state,
                consecutive_failures=state.consecutive_failures,
                attempts=state.attempts,
                successes=state.successes,
                failures=state.failures,
                total_latency_ms=state.total_latency_ms,
                opened_at=state.opened_at,
                open_until=state.open_until,
                retry_after_seconds=remaining,
                effective_recovery_timeout=state.effective_recovery_timeout,
                consecutive_opens=state.consecutive_opens,
                half_open_in_flight=state.half_open_in_flight,
                half_open_successes=state.half_open_successes,
                last_observed_at=state.last_observed_at,
                window_attempts=len(state.window),
                window_failures=window_failures,
            )

    def snapshots(self) -> tuple[CircuitBreakerSnapshot, ...]:
        with self._lock:
            keys = sorted(self._states)
        return tuple(self.snapshot(key) for key in keys)

    # -- 结果记录 ----------------------------------------------------------
    def record_success(
        self,
        key: str = "",
        *,
        latency_ms: float = 0.0,
    ) -> None:
        name = _key(key)
        with self._lock:
            state = self._state_locked(name)
            now = self._now()
            self._refresh_locked(state, now)
            latency = max(0.0, float(latency_ms))
            state.attempts += 1
            state.successes += 1
            state.total_latency_ms += latency
            state.last_observed_at = now
            if state.state is CircuitState.OPEN:
                return
            slow = (
                self.config.latency_threshold_ms > 0
                and latency > self.config.latency_threshold_ms
            )
            self._append_window_locked(state, slow)
            if state.state is CircuitState.HALF_OPEN:
                if state.half_open_in_flight > 0:
                    state.half_open_in_flight -= 1
                if slow:
                    self._open_locked(state, now)
                    return
                state.consecutive_failures = 0
                state.half_open_successes += 1
                if (
                    state.half_open_successes
                    >= self.config.success_threshold
                ):
                    self._close_locked(state, now)
                return
            if slow:
                state.consecutive_failures += 1
            else:
                state.consecutive_failures = 0
            if self._should_open_locked(state):
                self._open_locked(state, now)

    def record_failure(
        self,
        key: str = "",
        error: BaseException | None = None,
    ) -> None:
        del error  # 调用方保留异常用于日志；熔断状态只需要失败事实。
        name = _key(key)
        with self._lock:
            state = self._state_locked(name)
            now = self._now()
            self._refresh_locked(state, now)
            state.attempts += 1
            state.failures += 1
            state.consecutive_failures += 1
            state.last_observed_at = now
            self._append_window_locked(state, True)
            if state.state is CircuitState.HALF_OPEN:
                self._open_locked(state, now)
            elif state.state is CircuitState.CLOSED:
                if self._should_open_locked(state):
                    self._open_locked(state, now)

    # -- 生命周期管理 ------------------------------------------------------
    def force_open(self, key: str = "") -> None:
        """立即熔断指定 key，忽略当前状态。"""
        name = _key(key)
        with self._lock:
            state = self._state_locked(name)
            state.closed_at = 0.0
            state.consecutive_opens = 0
            self._open_locked(state, self._now())

    def reset(self, key: str | None = None) -> None:
        """重置单个 key 或全部状态回到 CLOSED。"""
        with self._lock:
            if key is None:
                self._states.clear()
                return
            self._states.pop(_key(key), None)

    @contextmanager
    def guard(self, key: str = "") -> Iterator[None]:
        """上下文管理器：准入、计时并按结果记录成功/失败。"""
        if not self.try_acquire(key):
            snap = self.snapshot(key)
            raise CircuitOpenError(
                key,
                state=snap.state,
                retry_after_seconds=snap.retry_after_seconds,
            )
        started = self._now()
        try:
            yield
        except BaseException as error:
            self.record_failure(key, error)
            raise
        else:
            elapsed_ms = max(0.0, (self._now() - started) * 1000.0)
            self.record_success(key, latency_ms=elapsed_ms)

    # -- 内部状态机 --------------------------------------------------------
    def _state_locked(self, name: str) -> _BreakerState:
        state = self._states.get(name)
        if state is None:
            state = _BreakerState()
            self._states[name] = state
        return state

    def _refresh_locked(self, state: _BreakerState, now: float) -> None:
        if state.state is CircuitState.OPEN and now >= state.open_until:
            state.state = CircuitState.HALF_OPEN
            state.half_open_in_flight = 0
            state.half_open_successes = 0

    def _open_locked(self, state: _BreakerState, now: float) -> None:
        config = self.config
        recently_closed = (
            state.closed_at > 0.0
            and now - state.closed_at <= config.flap_window_seconds
        )
        if state.state is CircuitState.CLOSED and not recently_closed:
            state.consecutive_opens = 1
        else:
            state.consecutive_opens = min(
                30, max(1, state.consecutive_opens) + 1)
        timeout = config.recovery_timeout
        if config.recovery_backoff > 1.0 and state.consecutive_opens > 1:
            timeout *= config.recovery_backoff ** (
                state.consecutive_opens - 1)
        timeout = min(config.max_recovery_timeout, timeout)
        state.effective_recovery_timeout = timeout
        state.state = CircuitState.OPEN
        state.opened_at = now
        state.open_until = now + timeout
        state.half_open_in_flight = 0
        state.half_open_successes = 0

    def _close_locked(self, state: _BreakerState, now: float) -> None:
        state.state = CircuitState.CLOSED
        state.consecutive_failures = 0
        state.opened_at = 0.0
        state.open_until = 0.0
        state.closed_at = now
        state.half_open_in_flight = 0
        state.half_open_successes = 0
        state.window.clear()

    def _append_window_locked(
        self,
        state: _BreakerState,
        failed: bool,
    ) -> None:
        size = self.config.window_size
        if size <= 0:
            return
        state.window.append(failed)
        while len(state.window) > size:
            state.window.popleft()

    def _should_open_locked(self, state: _BreakerState) -> bool:
        if state.consecutive_failures >= self.config.failure_threshold:
            return True
        config = self.config
        if (
            config.failure_rate_threshold <= 0.0
            or config.window_size <= 0
            or not state.window
        ):
            return False
        needed = min(config.minimum_calls, config.window_size)
        if len(state.window) < needed:
            return False
        failures = sum(1 for item in state.window if item)
        return (
            failures / len(state.window)
            >= config.failure_rate_threshold
        )

    def _now(self) -> float:
        return float(self._clock())


def _key(value: object) -> str:
    return str(value or "").strip()

