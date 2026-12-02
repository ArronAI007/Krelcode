"""Remote Agent discovery trust, update modes and push contracts."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import AsyncIterator, Mapping, Protocol, Sequence


class RemoteTaskUpdateMode(str, Enum):
    POLLING = "polling"
    STREAMING = "streaming"
    PUSH = "push"
    HYBRID = "hybrid"


@dataclass(frozen=True)
class RemoteAgentTrustEvidence:
    card_digest: str = ""
    signature: str = ""
    signature_algorithm: str = ""
    issuer: str = ""
    trust_domain: str = ""
    fetched_at: float = 0.0
    expires_at: float = 0.0
    verified: bool = False
    verification_method: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "card_digest", "signature", "signature_algorithm", "issuer",
            "trust_domain", "verification_method",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "fetched_at", max(0.0, float(self.fetched_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(self, "verified", bool(self.verified))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def valid_at(self, now: float | None = None) -> bool:
        current = time.time() if now is None else float(now)
        return (
            self.verified
            and bool(self.card_digest)
            and (not self.expires_at or current < self.expires_at)
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "card_digest": self.card_digest,
            "signature": self.signature,
            "signature_algorithm": self.signature_algorithm,
            "issuer": self.issuer,
            "trust_domain": self.trust_domain,
            "fetched_at": self.fetched_at,
            "expires_at": self.expires_at,
            "verified": self.verified,
            "verification_method": self.verification_method,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object] | None,
    ) -> "RemoteAgentTrustEvidence":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            card_digest=str(value.get("card_digest") or ""),
            signature=str(value.get("signature") or ""),
            signature_algorithm=str(
                value.get("signature_algorithm") or ""),
            issuer=str(value.get("issuer") or ""),
            trust_domain=str(value.get("trust_domain") or ""),
            fetched_at=_float(value.get("fetched_at")),
            expires_at=_float(value.get("expires_at")),
            verified=bool(value.get("verified", False)),
            verification_method=str(
                value.get("verification_method") or ""),
            metadata=_mapping(value.get("metadata")),
        )


@dataclass(frozen=True)
class RemotePushRegistration:
    registration_id: str
    remote_task_id: str
    callback_url: str
    nonce: str
    signature: str = ""
    issued_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "registration_id", "remote_task_id", "callback_url", "nonce",
            "signature",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.callback_url or not self.nonce:
            raise ValueError("Push registration 缺少 callback/nonce")
        object.__setattr__(
            self, "issued_at", max(0.0, float(self.issued_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def valid_at(self, now: float | None = None) -> bool:
        current = time.time() if now is None else float(now)
        return (
            bool(self.registration_id)
            and bool(self.remote_task_id)
            and (not self.expires_at or current < self.expires_at)
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "registration_id": self.registration_id,
            "remote_task_id": self.remote_task_id,
            "callback_url": self.callback_url,
            "nonce": self.nonce,
            "signature": self.signature,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "metadata": dict(self.metadata),
        }


def select_remote_update_mode(
    requested: RemoteTaskUpdateMode | str,
    supported: Sequence[RemoteTaskUpdateMode | str],
    *,
    callback_available: bool,
) -> RemoteTaskUpdateMode:
    """Resolve one safe update mode from declared capabilities."""
    resolution = RemoteTaskUpdateMode(requested)
    declared = {
        RemoteTaskUpdateMode(item) for item in supported
    } or {RemoteTaskUpdateMode.POLLING}
    if resolution is RemoteTaskUpdateMode.HYBRID:
        if RemoteTaskUpdateMode.STREAMING in declared:
            return RemoteTaskUpdateMode.HYBRID
        if (
            callback_available
            and RemoteTaskUpdateMode.PUSH in declared
        ):
            return RemoteTaskUpdateMode.PUSH
        return RemoteTaskUpdateMode.POLLING
    if resolution in declared:
        if resolution is RemoteTaskUpdateMode.PUSH and not callback_available:
            return RemoteTaskUpdateMode.POLLING
        return resolution
    return RemoteTaskUpdateMode.POLLING


class RemoteAgentStreamingPort(Protocol):
    def stream_events(
        self,
        binding: object,
        *,
        after_sequence: int = 0,
    ) -> AsyncIterator[object]: ...


class RemoteAgentPushPort(Protocol):
    async def register_push(
        self,
        binding: object,
        *,
        callback_url: str,
        nonce: str,
        expires_at: float = 0.0,
    ) -> RemotePushRegistration: ...


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _float(value: object) -> float:
    try:
        return float(value) if isinstance(value, (int, float, str)) else 0.0
    except (TypeError, ValueError):
        return 0.0


__all__ = [
    "RemoteAgentPushPort",
    "RemoteAgentStreamingPort",
    "RemoteAgentTrustEvidence",
    "RemotePushRegistration",
    "RemoteTaskUpdateMode",
    "select_remote_update_mode",
]
