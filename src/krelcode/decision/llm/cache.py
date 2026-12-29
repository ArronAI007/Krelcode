"""Provider-neutral prompt-cache capability negotiation.

Providers advertise what their wire protocol can actually use, while the user
configuration expresses intent (``auto`` / ``on`` / ``off`` / ``implicit`` /
``explicit``).  Negotiation happens before request construction so an adapter
never emits cache-control fields that its provider or model does not support.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional, Tuple

from krelcode.contracts.gateway_reliability import BatchJobState
from krelcode.core.errors import ConfigError


CACHE_MODE_NONE = "none"
CACHE_MODE_IMPLICIT = "implicit"
CACHE_MODE_EXPLICIT = "explicit"
CACHE_MODES = (
    CACHE_MODE_NONE,
    CACHE_MODE_IMPLICIT,
    CACHE_MODE_EXPLICIT,
)

CACHE_PREFERENCE_AUTO = "auto"
CACHE_PREFERENCE_ON = "on"
CACHE_PREFERENCE_OFF = "off"
CACHE_PREFERENCES = (
    CACHE_PREFERENCE_AUTO,
    CACHE_PREFERENCE_ON,
    CACHE_PREFERENCE_OFF,
    CACHE_MODE_IMPLICIT,
    CACHE_MODE_EXPLICIT,
)

CACHE_REASON_DISABLED = "disabled_by_preference"
CACHE_REASON_NO_SUPPORT = "provider_cache_unsupported"
CACHE_REASON_AUTO_EXPLICIT = "auto_selected_explicit"
CACHE_REASON_AUTO_IMPLICIT = "auto_selected_implicit"
CACHE_REASON_REQUESTED = "requested_mode_selected"
CACHE_REASON_FALLBACK_IMPLICIT = "explicit_unsupported_fell_back_to_implicit"
CACHE_REASON_IMPLICIT_UNSUPPORTED = "requested_implicit_unsupported"

_MODE_RANK = {
    CACHE_MODE_NONE: 0,
    CACHE_MODE_IMPLICIT: 1,
    CACHE_MODE_EXPLICIT: 2,
}
_PREFERENCE_ALIASES = {
    "": CACHE_PREFERENCE_AUTO,
    "default": CACHE_PREFERENCE_AUTO,
    "true": CACHE_PREFERENCE_ON,
    "enabled": CACHE_PREFERENCE_ON,
    "yes": CACHE_PREFERENCE_ON,
    "false": CACHE_PREFERENCE_OFF,
    "disabled": CACHE_PREFERENCE_OFF,
    "no": CACHE_PREFERENCE_OFF,
    "none": CACHE_PREFERENCE_OFF,
}


def normalize_cache_preference(value: object = CACHE_PREFERENCE_AUTO) -> str:
    """Normalize a TOML/CLI cache preference to a stable policy value.

    ``prompt_cache = true`` keeps working as a shorthand for ``on`` while the
    richer string form allows per-provider diagnostics.
    """
    if value is None:
        return CACHE_PREFERENCE_AUTO
    if isinstance(value, bool):
        return CACHE_PREFERENCE_ON if value else CACHE_PREFERENCE_OFF
    normalized = str(value).strip().lower()
    normalized = _PREFERENCE_ALIASES.get(normalized, normalized)
    if normalized not in CACHE_PREFERENCES:
        allowed = ", ".join(CACHE_PREFERENCES)
        raise ConfigError(
            f"未知 prompt_cache 值: {value!r}（可用: {allowed}）")
    return normalized


@dataclass(frozen=True)
class CacheCapabilities:
    """Cache modes and wire constraints advertised by one provider adapter."""

    modes: Tuple[str, ...] = ()
    preferred_mode: str = CACHE_MODE_NONE
    max_breakpoints: int = 0
    reports_cache_read: bool = False
    reports_cache_creation: bool = False
    supports_ttl: bool = False

    def __post_init__(self) -> None:
        modes = tuple(dict.fromkeys(str(mode).strip().lower() for mode in self.modes))
        invalid = [mode for mode in modes if mode not in CACHE_MODES]
        if invalid:
            raise ValueError(f"未知 provider cache mode: {invalid[0]}")
        supported = tuple(
            mode for mode in (CACHE_MODE_IMPLICIT, CACHE_MODE_EXPLICIT)
            if mode in modes
        )
        preferred = str(self.preferred_mode or "").strip().lower()
        if not preferred or preferred == CACHE_MODE_NONE:
            preferred = (
                max(supported, key=lambda mode: _MODE_RANK[mode])
                if supported else CACHE_MODE_NONE
            )
        if preferred not in CACHE_MODES:
            raise ValueError(f"未知 preferred cache mode: {self.preferred_mode}")
        if preferred != CACHE_MODE_NONE and preferred not in supported:
            raise ValueError(
                f"preferred cache mode 未在 capabilities 中声明: {preferred}")
        if self.max_breakpoints < 0:
            raise ValueError("max_breakpoints 不能为负数")
        object.__setattr__(self, "modes", supported)
        object.__setattr__(self, "preferred_mode", preferred)

    @property
    def available_modes(self) -> Tuple[str, ...]:
        return (CACHE_MODE_NONE, *self.modes)

    @property
    def supports_cache(self) -> bool:
        return bool(self.modes)

    def supports(self, mode: str) -> bool:
        return mode == CACHE_MODE_NONE or mode in self.modes

    def negotiate(
        self,
        preference: object = CACHE_PREFERENCE_AUTO,
    ) -> "CacheNegotiation":
        """Resolve user intent against the provider's actual capabilities."""
        requested = normalize_cache_preference(preference)
        if requested == CACHE_PREFERENCE_OFF:
            return CacheNegotiation._build(
                self, requested, CACHE_MODE_NONE, False,
                CACHE_REASON_DISABLED)
        if not self.modes:
            return CacheNegotiation._build(
                self, requested, CACHE_MODE_NONE, False,
                CACHE_REASON_NO_SUPPORT)

        if requested in (CACHE_PREFERENCE_AUTO, CACHE_PREFERENCE_ON):
            effective = (
                self.preferred_mode
                if self.preferred_mode != CACHE_MODE_NONE
                else max(self.modes, key=lambda mode: _MODE_RANK[mode])
            )
            reason = (
                CACHE_REASON_AUTO_EXPLICIT
                if effective == CACHE_MODE_EXPLICIT
                else CACHE_REASON_AUTO_IMPLICIT
            )
            return CacheNegotiation._build(
                self, requested, effective, False, reason)

        if requested == CACHE_MODE_EXPLICIT:
            if CACHE_MODE_EXPLICIT in self.modes:
                return CacheNegotiation._build(
                    self, requested, CACHE_MODE_EXPLICIT, False,
                    CACHE_REASON_REQUESTED)
            if CACHE_MODE_IMPLICIT in self.modes:
                return CacheNegotiation._build(
                    self, requested, CACHE_MODE_IMPLICIT, True,
                    CACHE_REASON_FALLBACK_IMPLICIT)
            return CacheNegotiation._build(
                self, requested, CACHE_MODE_NONE, False,
                CACHE_REASON_NO_SUPPORT)

        # Explicitly requesting implicit cache must not silently introduce a
        # stronger explicit cache-control contract on the wire.
        if CACHE_MODE_IMPLICIT in self.modes:
            return CacheNegotiation._build(
                self, requested, CACHE_MODE_IMPLICIT, False,
                CACHE_REASON_REQUESTED)
        return CacheNegotiation._build(
            self, requested, CACHE_MODE_NONE, False,
            CACHE_REASON_IMPLICIT_UNSUPPORTED)


@dataclass(frozen=True)
class CacheNegotiation:
    """The immutable result of one capability negotiation."""

    requested_mode: str
    effective_mode: str
    supported_modes: Tuple[str, ...]
    fallback: bool = False
    reason: str = ""
    max_breakpoints: int = 0
    reports_cache_read: bool = False
    reports_cache_creation: bool = False
    supports_ttl: bool = False

    def __post_init__(self) -> None:
        if self.requested_mode not in CACHE_PREFERENCES:
            raise ValueError(f"未知 requested cache mode: {self.requested_mode}")
        if self.effective_mode not in CACHE_MODES:
            raise ValueError(f"未知 effective cache mode: {self.effective_mode}")
        object.__setattr__(self, "supported_modes", tuple(self.supported_modes))

    @classmethod
    def _build(
        cls,
        capabilities: CacheCapabilities,
        requested_mode: str,
        effective_mode: str,
        fallback: bool,
        reason: str,
    ) -> "CacheNegotiation":
        return cls(
            requested_mode=requested_mode,
            effective_mode=effective_mode,
            supported_modes=capabilities.available_modes,
            fallback=fallback,
            reason=reason,
            max_breakpoints=capabilities.max_breakpoints,
            reports_cache_read=capabilities.reports_cache_read,
            reports_cache_creation=capabilities.reports_cache_creation,
            supports_ttl=capabilities.supports_ttl,
        )

    @property
    def enabled(self) -> bool:
        return self.effective_mode != CACHE_MODE_NONE

    @property
    def uses_explicit_control(self) -> bool:
        return self.effective_mode == CACHE_MODE_EXPLICIT

    def as_record(self) -> Mapping[str, object]:
        """Content-free diagnostics safe for logs, events and session records."""
        return {
            "requested_mode": self.requested_mode,
            "effective_mode": self.effective_mode,
            "supported_modes": list(self.supported_modes),
            "fallback": self.fallback,
            "reason": self.reason,
            "max_breakpoints": self.max_breakpoints,
            "reports_cache_read": self.reports_cache_read,
            "reports_cache_creation": self.reports_cache_creation,
            "supports_ttl": self.supports_ttl,
        }

@dataclass(frozen=True)
class CachedResponse:
    """Cached content-light read-only answer (stale marker added by wrapper)."""

    content: str
    provider: str
    model: str
    created_at: float


def response_cache_key(
    *,
    provider: str,
    model: str,
    messages: object,
    tools: object = None,
) -> str:
    payload = {
        "provider": str(provider or ""),
        "model": str(model or ""),
        "messages": messages,
        "tools": tools,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def prepared_request_cache_key(
    *,
    provider: str,
    model: str,
    payload_digest: str,
) -> str:
    return response_cache_key(
        provider=provider,
        model=model,
        messages={"payload_digest": str(payload_digest or "")},
        tools=None,
    )


class ResponseCache:
    """Bounded process-local TTL cache and exact-request single-flight table.

    One instance can be shared by the main gateway and every scoped
    gateway/agent.  Identical read-only requests then share both the in-flight
    call and the completed answer, while different keys still run in parallel.
    """

    def __init__(
        self,
        *,
        max_entries: int = 128,
        ttl_seconds: float = 300.0,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.max_entries = max(1, int(max_entries))
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self._clock = clock or time.monotonic
        self._entries: dict[str, CachedResponse] = {}
        self._inflight: dict[str, asyncio.Lock] = {}
        self._lock = threading.RLock()

    def inflight_lock(self, key: str) -> asyncio.Lock:
        """Return the shared single-flight lock for one exact request key."""
        with self._lock:
            lock = self._inflight.get(key)
            if lock is None:
                if len(self._inflight) >= 256:
                    self._inflight = {
                        item_key: item_lock
                        for item_key, item_lock in self._inflight.items()
                        if item_lock.locked()
                    }
                lock = asyncio.Lock()
                self._inflight[key] = lock
            return lock

    def get(self, key: str) -> Optional[CachedResponse]:
        with self._lock:
            cached = self._entries.get(key)
            if cached is None:
                return None
            if (
                self.ttl_seconds <= 0
                or self._clock() - cached.created_at > self.ttl_seconds
            ):
                self._entries.pop(key, None)
                return None
            return cached

    def put(
        self,
        key: str,
        content: str,
        *,
        provider: str = "",
        model: str = "",
    ) -> None:
        if not str(content or "").strip():
            return
        with self._lock:
            self._entries[key] = CachedResponse(
                content=str(content),
                provider=str(provider or ""),
                model=str(model or ""),
                created_at=self._clock(),
            )
            while len(self._entries) > self.max_entries:
                oldest = next(iter(self._entries))
                self._entries.pop(oldest, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._inflight.clear()


class BatchJobError(RuntimeError):
    """Invalid or unsupported offline batch operation."""


class BatchJobTimeout(BatchJobError):
    """Polling deadline elapsed while a provider batch is still running."""


class InMemoryBatchJobStore:
    """In-process durable-view substitute for tests and short-lived jobs."""

    def __init__(self) -> None:
        self._states: dict[str, BatchJobState] = {}

    def save(self, state: BatchJobState) -> None:
        self._states[state.job_id] = state

    def load(self, job_id: str) -> Optional[BatchJobState]:
        return self._states.get(str(job_id or "").strip())

    def list_pending(self) -> tuple[BatchJobState, ...]:
        return tuple(
            state for state in self._states.values() if not state.terminal)


class JsonBatchJobStore:
    """Restart-safe JSON journal for provider-native offline batch jobs."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _read(self) -> dict[str, dict[str, object]]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BatchJobError(
                f"batch job journal 损坏或不可读: {self.path}: {exc}"
            ) from exc
        if not isinstance(raw, dict):
            raise BatchJobError(f"batch job journal 格式非法: {self.path}")
        return {
            str(key): dict(value)
            for key, value in raw.items()
            if isinstance(value, dict)
        }

    def save(self, state: BatchJobState) -> None:
        data = self._read()
        data[state.job_id] = state.to_dict()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(f".{self.path.name}.tmp")
        temp.write_text(
            json.dumps(data, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        temp.replace(self.path)

    def load(self, job_id: str) -> Optional[BatchJobState]:
        raw = self._read().get(str(job_id or "").strip())
        return BatchJobState.from_dict(raw) if raw is not None else None

    def list_pending(self) -> tuple[BatchJobState, ...]:
        states = []
        for raw in self._read().values():
            try:
                state = BatchJobState.from_dict(raw)
            except (TypeError, ValueError):
                continue
            if not state.terminal:
                states.append(state)
        return tuple(states)


__all__ = [
    "CACHE_MODES",
    "BatchJobError",
    "BatchJobTimeout",
    "InMemoryBatchJobStore",
    "JsonBatchJobStore",
    "CACHE_PREFERENCES",
    "CacheCapabilities",
    "CacheNegotiation",
    "CachedResponse",
    "ResponseCache",
    "normalize_cache_preference",
    "prepared_request_cache_key",
    "response_cache_key",
]
