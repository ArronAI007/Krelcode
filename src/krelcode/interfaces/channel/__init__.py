"""Thin multi-channel adapters over Krelcode Session, Task and events."""

from .adapters import repl_input_event, stream_json_input_event
from .audit import ChannelAuditAdapter, MemoryChannelAudit
from .bindings import LocalChannelBindingStore
from .identity import ChannelIdentityRule, StaticChannelIdentityResolver
from .input import ChannelInputNormalizer, ChannelInputRejected
from .feishu import (
    FeishuCallbackResult,
    FeishuChannelConnector,
    FeishuConnectorConfig,
    FeishuConnectorError,
)
from .render import ChannelEventRenderer
from .runtime_adapter import AgentRuntimeChannelTaskPort
from .service import ChannelService, NullChannelAudit

__all__ = [
    "ChannelEventRenderer",
    "ChannelAuditAdapter",
    "AgentRuntimeChannelTaskPort",
    "ChannelIdentityRule",
    "ChannelInputNormalizer",
    "ChannelInputRejected",
    "FeishuCallbackResult",
    "FeishuChannelConnector",
    "FeishuConnectorConfig",
    "FeishuConnectorError",
    "ChannelService",
    "LocalChannelBindingStore",
    "MemoryChannelAudit",
    "NullChannelAudit",
    "StaticChannelIdentityResolver",
    "repl_input_event",
    "stream_json_input_event",
]
