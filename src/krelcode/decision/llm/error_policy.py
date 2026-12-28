"""Classify LLM failures before choosing retry, fallback or failure."""

from __future__ import annotations

import asyncio
import json

from krelcode.core.errors import LLMErrorClassification, LLMErrorKind, LLMError, LLMHTTPError
from .streaming import LLMStreamProtocolError, LLMStreamTruncatedError

_CONTEXT_MARKERS = (
    "context length",
    "context_length",
    "context window",
    "maximum context",
    "prompt is too long",
    "too many tokens",
    "token limit",
)
_JSON_PARSE_MARKERS = (
    "invalid json",
    "malformed json",
    "json parse",
    "jsonparse",
    "jsondecode",
    "json decode",
    "非法 json",
    "sse data 非法 json",
    "json 解析",
)
_MODERATION_MARKERS = (
    "content policy",
    "content_policy",
    "content_filter",
    "content moderation",
    "moderation",
    "safety policy",
    "policy violation",
    "内容审核",
    "内容安全",
    "敏感内容",
)
_PROTOCOL_MARKERS = (
    "parse",
    "json",
    "protocol",
    "stream",
    "response body",
    "malformed",
)
_TRANSIENT_MARKERS = (
    "unavailable",
    "overloaded",
    "temporar",
    "try again",
    "connection reset",
)
_NETWORK_MARKERS = (
    "network",
    "connection",
    "timed out",
    "timeout",
)


def classify_llm_error(
    error: BaseException,
    *,
    committed: bool = False,
) -> LLMErrorClassification:
    """Return a stable error category and whether recovery is allowed."""

    classification = _base_classification(error)
    if not committed:
        return classification
    return LLMErrorClassification(
        kind=classification.kind,
        retryable=False,
        fallback_allowed=False,
        terminal=True,
        requires_context_compression=(
            classification.requires_context_compression),
        status=classification.status,
        retry_after_seconds=classification.retry_after_seconds,
        reason="response already committed to the caller",
    )


def budget_exhausted(
    reason: str,
) -> LLMErrorClassification:
    return LLMErrorClassification(
        kind=LLMErrorKind.BUDGET_EXHAUSTED,
        retryable=False,
        fallback_allowed=False,
        terminal=True,
        reason=reason,
    )


def _base_classification(
    error: BaseException,
) -> LLMErrorClassification:
    if isinstance(error, (LLMStreamProtocolError, LLMStreamTruncatedError)):
        message = str(error).lower()
        return _protocol_error(
            reason=str(error),
            retryable=(
                isinstance(error, LLMStreamProtocolError)
                and _contains(message, _JSON_PARSE_MARKERS)
            ),
        )
    if isinstance(error, LLMHTTPError):
        return _http_classification(error)
    message = str(error).lower()
    if _contains(message, _MODERATION_MARKERS):
        return _content_moderation(reason=str(error))
    if _contains(message, _CONTEXT_MARKERS):
        return _context_length(reason=str(error))
    if isinstance(error, json.JSONDecodeError):
        return _protocol_error(reason=str(error), retryable=True)
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return _network_unknown(reason=str(error) or "timeout")
    if isinstance(error, (ConnectionError, OSError)):
        return _network_unknown(reason=str(error) or type(error).__name__)
    if isinstance(error, LLMError):
        if isinstance(error, LLMStreamProtocolError) and _contains(
            message, _JSON_PARSE_MARKERS
        ):
            return _protocol_error(reason=str(error), retryable=True)
        if _contains(message, _JSON_PARSE_MARKERS):
            return _protocol_error(reason=str(error), retryable=True)
        if _contains(message, _PROTOCOL_MARKERS):
            return _protocol_error(reason=str(error))
        if _contains(message, _NETWORK_MARKERS):
            return _network_unknown(reason=str(error))
        return _network_unknown(
            reason=str(error) or type(error).__name__)
    if isinstance(error, RuntimeError) and _contains(
        message, _TRANSIENT_MARKERS
    ):
        return _server_transient(reason=str(error))
    if isinstance(error, (TypeError, ValueError)):
        return _invalid_request(reason=str(error) or type(error).__name__)
    return _protocol_error(
        reason=str(error) or type(error).__name__)


def _http_classification(error: LLMHTTPError) -> LLMErrorClassification:
    status = int(error.status)
    reason = str(error)
    retry_after = error.retry_after
    if status == 401:
        return LLMErrorClassification(
            kind=LLMErrorKind.AUTH,
            retryable=False,
            fallback_allowed=False,
            terminal=True,
            status=status,
            reason=reason,
        )
    if status == 403:
        return LLMErrorClassification(
            kind=LLMErrorKind.PERMISSION,
            retryable=False,
            fallback_allowed=False,
            terminal=True,
            status=status,
            reason=reason,
        )
    if status == 429:
        return LLMErrorClassification(
            kind=LLMErrorKind.RATE_LIMITED,
            retryable=True,
            fallback_allowed=True,
            terminal=False,
            status=status,
            retry_after_seconds=retry_after,
            reason=reason,
        )
    if status == 408:
        return LLMErrorClassification(
            kind=LLMErrorKind.NETWORK_UNKNOWN,
            retryable=True,
            fallback_allowed=True,
            terminal=False,
            status=status,
            reason=reason,
        )
    if status in (409, 425) or 500 <= status < 600:
        return LLMErrorClassification(
            kind=LLMErrorKind.SERVER_TRANSIENT,
            retryable=True,
            fallback_allowed=True,
            terminal=False,
            status=status,
            retry_after_seconds=retry_after,
            reason=reason,
        )
    if _contains(error.body.lower(), _MODERATION_MARKERS):
        return _content_moderation(status=status, reason=reason)
    if _contains(error.body.lower(), _CONTEXT_MARKERS):
        return _context_length(status=status, reason=reason)
    if 400 <= status < 500:
        return _invalid_request(status=status, reason=reason)
    return _protocol_error(status=status, reason=reason)


def _context_length(
    *,
    status: int | None = None,
    reason: str,
) -> LLMErrorClassification:
    return LLMErrorClassification(
        kind=LLMErrorKind.CONTEXT_LENGTH,
        retryable=False,
        fallback_allowed=False,
        terminal=True,
        requires_context_compression=True,
        status=status,
        reason=reason,
    )


def _content_moderation(
    *,
    status: int | None = None,
    reason: str,
) -> LLMErrorClassification:
    return LLMErrorClassification(
        kind=LLMErrorKind.CONTENT_MODERATION,
        retryable=False,
        fallback_allowed=False,
        terminal=True,
        status=status,
        reason=reason,
    )


def _invalid_request(
    *,
    status: int | None = None,
    reason: str,
) -> LLMErrorClassification:
    return LLMErrorClassification(
        kind=LLMErrorKind.INVALID_REQUEST,
        retryable=False,
        fallback_allowed=False,
        terminal=True,
        status=status,
        reason=reason,
    )


def _server_transient(
    *,
    status: int | None = None,
    reason: str,
) -> LLMErrorClassification:
    return LLMErrorClassification(
        kind=LLMErrorKind.SERVER_TRANSIENT,
        retryable=True,
        fallback_allowed=True,
        terminal=False,
        status=status,
        reason=reason,
    )


def _network_unknown(
    *,
    status: int | None = None,
    reason: str,
) -> LLMErrorClassification:
    return LLMErrorClassification(
        kind=LLMErrorKind.NETWORK_UNKNOWN,
        retryable=True,
        fallback_allowed=True,
        terminal=False,
        status=status,
        reason=reason,
    )


def _protocol_error(
    *,
    status: int | None = None,
    reason: str,
    retryable: bool = False,
) -> LLMErrorClassification:
    return LLMErrorClassification(
        kind=LLMErrorKind.PROTOCOL_ERROR,
        retryable=retryable,
        fallback_allowed=status is None or 500 <= status < 600,
        terminal=False,
        status=status,
        reason=reason,
    )


def _contains(value: str, markers: tuple[str, ...]) -> bool:
    return any(marker in value for marker in markers)


__all__ = [
    "budget_exhausted",
    "classify_llm_error",
]
