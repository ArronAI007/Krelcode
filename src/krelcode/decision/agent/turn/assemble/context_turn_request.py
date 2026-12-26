"""Provider-ready result contract for one Context turn."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from krelcode.decision.agent.context.context_source import ContextAssembly
from krelcode.core.context_usage import ContextUsageSnapshot
from krelcode.core.messages import Message
from krelcode.decision.llm.base import PreparedLLMRequest


@dataclass(frozen=True)
class ContextTurnRequest:
    messages: List[Message]
    context_assembly: ContextAssembly
    snapshot: ContextUsageSnapshot
    prepared: Optional[PreparedLLMRequest]


__all__ = ["ContextTurnRequest"]
