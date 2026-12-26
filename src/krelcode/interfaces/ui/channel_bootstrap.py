"""Default Channel binding for the interactive CLI Runner."""
from __future__ import annotations


from krelcode.core.layout import WorkspaceLayout
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.interfaces.channel.bindings import LocalChannelBindingStore
from krelcode.interfaces.channel.identity import StaticChannelIdentityResolver
from krelcode.interfaces.channel.input import ChannelInputNormalizer
from krelcode.interfaces.channel.render import ChannelEventRenderer
from krelcode.interfaces.channel.runtime_adapter import AgentRuntimeChannelTaskPort
from krelcode.interfaces.channel.service import ChannelService
from krelcode.contracts.channel import ChannelCapabilities, ChannelIdentity, ChannelPolicy, ChannelThreadRef
from krelcode.contracts.identity import RuntimeIdentity
from krelcode.core.redact import SecretRedactor


@dataclass(frozen=True)
class ReplChannelBootstrap:
    service: ChannelService
    thread: ChannelThreadRef
    identity: ChannelIdentity
    capabilities: ChannelCapabilities


def build_repl_channel_bootstrap(
    runtime: AgentRuntime,
    loop: AgentLoop,
    *,
    session_path: Optional[Path],
    redactor: Optional[SecretRedactor],
) -> ReplChannelBootstrap:
    principal = loop.tool_context.principal
    principal_id = str(getattr(principal, "subject", "") or "local")
    tenant_id = str(getattr(principal, "issuer", "") or "local")
    thread = ChannelThreadRef(
        "cli",
        str(session_path.stem) if session_path is not None else "cli",
    )
    identity = ChannelIdentity(
        "cli", principal_id, tenant_id=tenant_id)
    service = ChannelService(
        identity_resolver=StaticChannelIdentityResolver(
            {},
            fallback_template=RuntimeIdentity(
                principal_id=principal_id,
                tenant_id=tenant_id,
                auth_method="channel",
            ),
        ),
        bindings=LocalChannelBindingStore(
            WorkspaceLayout.for_workspace(loop.tool_context.workspace_root).channel_bindings),
        tasks=AgentRuntimeChannelTaskPort(runtime),
        normalizer=ChannelInputNormalizer(),
        renderer=ChannelEventRenderer(redactor=redactor),
        policy=ChannelPolicy(),
    )
    return ReplChannelBootstrap(
        service=service,
        thread=thread,
        identity=identity,
        capabilities=ChannelCapabilities(
            supports_threads=True,
            supports_cards=False,
            supports_buttons=False,
            supports_markdown=True,
            max_text_chars=120_000,
        ),
    )


__all__ = ["ReplChannelBootstrap", "build_repl_channel_bootstrap"]
