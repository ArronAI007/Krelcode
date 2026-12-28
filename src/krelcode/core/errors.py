"""内核错误类型。所有层的可预期异常都派生自 KrelcodeError。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, Optional


class KrelcodeError(Exception):
    """基类：可预期的业务错误（用于向用户/LLM 展示，而非崩溃）。"""


class ConfigError(KrelcodeError):
    """配置问题：缺少 API key、未知 provider、非法配置等。"""


class LLMError(KrelcodeError):
    """LLM 调用失败（网络、HTTP 错误、响应格式非法等）。"""


class LLMHTTPError(LLMError):
    """LLM 端点返回非 2xx：带 status、响应体与响应头，便于诊断与重试决策。"""

    def __init__(self, status: int, body: str, provider: str = "",
                 headers: Optional[Dict[str, str]] = None) -> None:
        prefix = f"[{provider}] " if provider else ""
        super().__init__(f"{prefix}LLM HTTP {status}: {body[:2000]}")
        self.status = status
        self.body = body
        self.provider = provider
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}

    @property
    def retry_after(self) -> Optional[float]:
        """Retry-After 头（秒）；缺失/不可解析（含 HTTP-date 形式）返回 None。"""
        raw = self.headers.get("retry-after")
        if raw is None:
            return None
        try:
            value = float(str(raw).strip())
            return value if value >= 0 else None
        except ValueError:
            return None


class LLMErrorKind(str, Enum):
    RATE_LIMITED = "rate_limited"
    AUTH = "auth"
    PERMISSION = "permission"
    INVALID_REQUEST = "invalid_request"
    CONTEXT_LENGTH = "context_length"
    CONTENT_MODERATION = "content_moderation"
    SERVER_TRANSIENT = "server_transient"
    NETWORK_UNKNOWN = "network_unknown"
    PROTOCOL_ERROR = "protocol_error"
    BUDGET_EXHAUSTED = "budget_exhausted"


class LLMRecoveryAction(str, Enum):
    RETRY_SAME_TARGET = "retry_same_target"
    FALLBACK_TARGET = "fallback_target"
    COMPACT_CONTEXT = "compact_context"
    FAIL = "fail"


@dataclass(frozen=True)
class LLMErrorClassification:
    kind: LLMErrorKind | str
    retryable: bool
    fallback_allowed: bool
    terminal: bool
    requires_context_compression: bool = False
    status: int | None = None
    retry_after_seconds: float | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", LLMErrorKind(self.kind))
        object.__setattr__(self, "retryable", bool(self.retryable))
        object.__setattr__(
            self, "fallback_allowed", bool(self.fallback_allowed))
        object.__setattr__(self, "terminal", bool(self.terminal))
        object.__setattr__(
            self,
            "requires_context_compression",
            bool(self.requires_context_compression),
        )
        if self.status is not None:
            object.__setattr__(self, "status", int(self.status))
        if self.retry_after_seconds is not None:
            object.__setattr__(
                self,
                "retry_after_seconds",
                max(0.0, float(self.retry_after_seconds)),
            )
        object.__setattr__(self, "reason", str(self.reason or "").strip())

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": _enum_value(self.kind),
            "retryable": self.retryable,
            "fallback_allowed": self.fallback_allowed,
            "terminal": self.terminal,
            "requires_context_compression": (
                self.requires_context_compression),
            "status": self.status,
            "retry_after_seconds": self.retry_after_seconds,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LLMRecoveryDecision:
    classification: LLMErrorClassification
    action: LLMRecoveryAction | str
    delay_seconds: float = 0.0
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "action", LLMRecoveryAction(self.action))
        object.__setattr__(
            self, "delay_seconds",
            max(0.0, float(self.delay_seconds)),
        )
        object.__setattr__(self, "reason", str(self.reason or "").strip())


def _enum_value(value: object) -> str:
    return str(getattr(value, "value", value))


class ToolNotFoundError(KrelcodeError):
    """LLM 请求了未注册的工具。"""
