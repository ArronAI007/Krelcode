"""LLM gateway error types."""

from krelcode.contracts.gateway_reliability import LLMErrorClassification


class LLMGatewayError(RuntimeError):
    """Base error for model gateway execution."""


class LLMGatewayDenied(LLMGatewayError):
    """A model call was rejected by gateway admission policy."""


class LLMGatewayBudgetExhausted(LLMGatewayError):
    """A deadline, attempt or cost budget prevented another model attempt."""

    def __init__(self, classification: LLMErrorClassification) -> None:
        self.classification = classification
        super().__init__(classification.reason or "LLM call budget exhausted")


class LLMGatewayContextLengthError(LLMGatewayError):
    """Context overflow handed back to the harness without model fallback."""

    def __init__(self, classification: LLMErrorClassification) -> None:
        self.classification = classification
        super().__init__(
            classification.reason or "LLM context window exceeded")


__all__ = [
    "LLMGatewayBudgetExhausted",
    "LLMGatewayContextLengthError",
    "LLMGatewayDenied",
    "LLMGatewayError",
]
