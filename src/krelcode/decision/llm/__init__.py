"""llm 层门面：统一 Provider 机制的公开入口。"""

from importlib import import_module as _import_module

_MODULES = (
    ".base",
    ".cache",
    ".cache_planner",
    ".error_policy",
    ".streaming",
    ".providers.anthropic",
    ".providers.gemini",
    ".providers.mock",
    ".providers.openai",
    ".registry",
    ".transport",
)

__all__ = [
    "LLMProvider", "PreparedLLMProvider", "PreparedLLMRequest",
    "LLMEvent", "TextDelta", "StreamFinished", "StreamTimingEvent", "ToolSpec",
    "SSEParseLimits", "ContentRetentionMode", "ContentRetentionPolicy",
    "StreamRetentionStats", "StreamTermination",
    "SystemPromptBlock", "SystemPromptBlocks", "EvidenceBlock", "EvidenceChannel",
    "CacheCapabilities", "CacheNegotiation", "normalize_cache_preference",
    "CacheBreakpointCandidate", "CacheBreakpointPlan", "CacheBreakpointPlanner",
    "DEFAULT_CACHE_BREAKPOINT_PLANNER", "plan_cache_breakpoints",
    "CACHE_BREAKPOINT_PLANNER_VERSION", "CACHE_BREAKPOINT_STRATEGY",
    "CACHE_MODE_NONE", "CACHE_MODE_IMPLICIT", "CACHE_MODE_EXPLICIT",
    "CACHE_PREFERENCE_AUTO", "CACHE_PREFERENCE_ON", "CACHE_PREFERENCE_OFF",
    "EVIDENCE_BLOCKS_META_KEY", "explicit_evidence_blocks",
    "explicit_evidence_channel", "resolve_evidence_channel",
    "ToolCallStartedDelta", "ToolCallArgumentsDelta", "ToolCallReady",
    "ProviderCapabilities", "collect", "normalize_usage",
    "prepare_http_request", "cache_segment", "stable_system_prefix",
    "supports_keyword_argument",
    "resolve_system_prompt_blocks",
    "classify_llm_error",
    "FINISH_STOP", "FINISH_TOOLS", "FINISH_LENGTH",
    "OpenAIProvider", "AnthropicProvider", "GeminiProvider", "MockProvider",
    "ProviderSettings", "create_provider", "resolve_settings", "register",
    "list_providers",
    "Transport", "TransportResponse", "UrllibTransport",
]


def __getattr__(name: str) -> object:
    if name not in __all__:
        raise AttributeError(name)
    for relative in _MODULES:
        module = _import_module(relative, __name__)
        try:
            value = getattr(module, name)
        except AttributeError:
            continue
        globals()[name] = value
        return value
    raise AttributeError(name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
