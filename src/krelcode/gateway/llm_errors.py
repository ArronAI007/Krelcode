"""LLM gateway error types."""


class LLMGatewayError(RuntimeError):
    """Base error for model gateway execution."""


class LLMGatewayDenied(LLMGatewayError):
    """A model call was rejected by gateway admission policy."""


__all__ = ["LLMGatewayDenied", "LLMGatewayError"]
