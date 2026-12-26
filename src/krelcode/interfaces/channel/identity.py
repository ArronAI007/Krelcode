"""External Channel identity to platform RuntimeIdentity mapping."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional

from krelcode.contracts.channel import ChannelIdentity, ChannelIdentityResolverPort
from krelcode.contracts.identity import RuntimeIdentity


@dataclass(frozen=True)
class ChannelIdentityRule:
    platform_principal_id: str
    tenant_id: str
    organization_id: str = ""
    scopes: tuple[str, ...] = ()
    metadata: Mapping[str, object] | None = None


class StaticChannelIdentityResolver(ChannelIdentityResolverPort):
    """Explicit per-channel identity map with a fail-closed fallback policy."""

    def __init__(
        self,
        rules: Mapping[
            tuple[str, str],
            ChannelIdentityRule | RuntimeIdentity,
        ],
        *,
        fallback_template: Optional[RuntimeIdentity] = None,
    ) -> None:
        self.rules = dict(rules)
        self.fallback_template = fallback_template

    def resolve(self, identity: ChannelIdentity) -> RuntimeIdentity:
        configured = self.rules.get(
            (identity.channel_id, identity.external_user_id))
        if isinstance(configured, RuntimeIdentity):
            return configured
        if isinstance(configured, ChannelIdentityRule):
            return RuntimeIdentity(
                principal_id=configured.platform_principal_id,
                tenant_id=configured.tenant_id,
                organization_id=configured.organization_id,
                auth_method="channel",
                scopes=configured.scopes,
                metadata={
                    **dict(configured.metadata or {}),
                    "channel_id": identity.channel_id,
                    "external_user_id": identity.external_user_id,
                },
            )
        if self.fallback_template is None:
            raise PermissionError(
                "未映射的 Channel 身份: "
                f"{identity.channel_id}/{identity.external_user_id}")
        return RuntimeIdentity(
            principal_id=identity.external_user_id,
            tenant_id=(
                identity.tenant_id
                or self.fallback_template.tenant_id
                or "local"),
            organization_id=(
                identity.organization_id
                or self.fallback_template.organization_id),
            auth_method="channel",
            scopes=self.fallback_template.scopes,
            metadata={
                **dict(self.fallback_template.metadata),
                "channel_id": identity.channel_id,
                "external_user_id": identity.external_user_id,
            },
        )


__all__ = ["ChannelIdentityRule", "StaticChannelIdentityResolver"]
