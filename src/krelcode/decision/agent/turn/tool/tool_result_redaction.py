"""Redaction for provider-neutral tool result blocks."""

from __future__ import annotations

from typing import Any, Dict, cast

from krelcode.core.messages import (
    ImageBlock,
    ResourceBlock,
    StructuredBlock,
    TextBlock,
    ToolResultBlock,
)
from krelcode.core.redact import SecretRedactor
from krelcode.decision.agent.turn.tool.tool_support import redact_json


def redact_tool_block(
    block: ToolResultBlock,
    redactor: SecretRedactor | None,
) -> ToolResultBlock:
    if redactor is None:
        return block
    redact = redactor.redact
    if isinstance(block, TextBlock):
        return TextBlock(redact(block.text))
    if isinstance(block, ImageBlock):
        return ImageBlock(block.media_type, block.data_b64, redact(block.alt))
    if isinstance(block, ResourceBlock):
        return ResourceBlock(
            uri=redact(block.uri),
            name=redact(block.name) if block.name else None,
            mime_type=block.mime_type,
            text=redact(block.text) if block.text else None,
            blob=block.blob,
        )
    if isinstance(block, StructuredBlock):
        return StructuredBlock(cast(
            Dict[str, Any], redact_json(block.data, redact)))
    return block


__all__ = ["redact_tool_block"]
