"""Bounded, redacted benchmark error text."""

from __future__ import annotations

from krelcode.core.errors import ConfigError, LLMHTTPError
from krelcode.core.redact import SecretRedactor


def safe_error(
    error: BaseException,
    redactor: SecretRedactor | None = None,
) -> str:
    """Keep diagnostics useful without copying provider response bodies."""
    if isinstance(error, LLMHTTPError):
        provider = f"[{error.provider}] " if error.provider else ""
        return f"LLMHTTPError: {provider}HTTP {error.status}"
    message = " ".join(str(error).split())
    message = (redactor or SecretRedactor()).redact(message)
    limit = 500 if isinstance(error, ConfigError) else 240
    return f"{type(error).__name__}: {message[:limit]}"


__all__ = ["safe_error"]
