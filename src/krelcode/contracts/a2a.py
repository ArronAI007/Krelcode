"""Explicit Agent2Agent protocol mapping contracts."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Sequence

from .artifact import ArtifactRef
from .communication import CommunicationContract
from .remote_task import remote_task_status
from krelcode.contracts.remote_update import RemoteAgentTrustEvidence, RemoteTaskUpdateMode
from krelcode.contracts.remote_wire import RemoteTaskEventKind, RemoteTaskStatus
from krelcode.contracts.remote_agent import RemoteAgentDescriptor


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


def _mapping(value: object) -> Mapping[str, object]:
    return MappingProxyType(
        dict(value) if isinstance(value, Mapping) else {})


@dataclass(frozen=True)
class A2AAgentSkill:
    skill_id: str
    name: str
    description: str = ""
    tags: tuple[str, ...] = ()
    input_modes: tuple[str, ...] = ()
    output_modes: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("skill_id", "name", "description"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.skill_id or not self.name:
            raise ValueError("A2AAgentSkill 缺少 id/name")
        for name in ("tags", "input_modes", "output_modes"):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "A2AAgentSkill":
        return cls(
            skill_id=str(raw.get("id") or raw.get("skill_id") or ""),
            name=str(raw.get("name") or ""),
            description=str(raw.get("description") or ""),
            tags=_strings(raw.get("tags")),
            input_modes=_strings(
                raw.get("inputModes") or raw.get("input_modes")),
            output_modes=_strings(
                raw.get("outputModes") or raw.get("output_modes")),
            metadata=_mapping(raw.get("metadata")),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.skill_id,
            "name": self.name,
            "description": self.description,
            "tags": list(self.tags),
            "inputModes": list(self.input_modes),
            "outputModes": list(self.output_modes),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class A2AAgentCard:
    agent_id: str
    name: str
    url: str
    version: str = "1"
    protocol_version: str = ""
    description: str = ""
    capabilities: tuple[str, ...] = ()
    input_modes: tuple[str, ...] = ("text/plain",)
    output_modes: tuple[str, ...] = ("text/plain", "application/octet-stream")
    skills: tuple[A2AAgentSkill, ...] = ()
    security_schemes: tuple[str, ...] = ()
    update_modes: tuple[RemoteTaskUpdateMode, ...] = (
        RemoteTaskUpdateMode.POLLING,)
    card_digest: str = ""
    signature: str = ""
    signature_algorithm: str = ""
    issuer: str = ""
    trust_domain: str = ""
    fetched_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    verified: bool = False
    verification_method: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "agent_id", "name", "url", "version", "protocol_version",
            "description", "card_digest", "signature",
            "signature_algorithm", "issuer", "trust_domain",
            "verification_method",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.agent_id or not self.name:
            raise ValueError("A2AAgentCard 缺少 agent/name")
        for name in (
            "capabilities", "input_modes", "output_modes",
            "security_schemes",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(self, "skills", tuple(self.skills))
        object.__setattr__(
            self,
            "update_modes",
            tuple(dict.fromkeys(
                RemoteTaskUpdateMode(item) for item in self.update_modes
            )),
        )
        object.__setattr__(
            self, "fetched_at", max(0.0, float(self.fetched_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(self, "verified", bool(self.verified))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    @classmethod
    def from_wire(
        cls,
        raw: Mapping[str, object],
        *,
        agent_id: str = "",
        issuer: str = "",
        trust_domain: str = "",
        signature: str = "",
        signature_algorithm: str = "",
        verified: bool = False,
        verification_method: str = "",
        fetched_at: float | None = None,
        expires_at: float = 0.0,
    ) -> "A2AAgentCard":
        capabilities_raw = raw.get("capabilities")
        capabilities = (
            capabilities_raw if isinstance(capabilities_raw, Mapping) else {})
        skills_raw = raw.get("skills")
        update_modes: list[RemoteTaskUpdateMode] = [
            RemoteTaskUpdateMode.POLLING]
        if bool(capabilities.get("streaming")):
            update_modes.append(RemoteTaskUpdateMode.STREAMING)
        if bool(capabilities.get("pushNotifications")):
            update_modes.append(RemoteTaskUpdateMode.PUSH)
        digest = hashlib.sha256(json.dumps(
            dict(raw),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()
        resolved_agent_id = (
            str(agent_id or raw.get("agentId") or raw.get("name") or "")
            .strip().replace(" ", "-").lower()
        )
        card = dict(raw)
        raw_metadata = raw.get("metadata")
        security_raw = raw.get("securitySchemes")
        card_metadata = {
            **(
                dict(raw_metadata)
                if isinstance(raw_metadata, Mapping) else {}),
            "a2a_card": card,
        }
        return cls(
            agent_id=resolved_agent_id,
            name=str(raw.get("name") or resolved_agent_id),
            url=str(raw.get("url") or ""),
            version=str(raw.get("version") or "1"),
            protocol_version=str(
                raw.get("protocolVersion")
                or raw.get("protocol_version") or ""),
            description=str(raw.get("description") or ""),
            capabilities=tuple(sorted(
                str(key) for key, value in capabilities.items()
                if bool(value))),
            input_modes=_strings(
                raw.get("defaultInputModes")
                or raw.get("default_input_modes")) or ("text/plain",),
            output_modes=_strings(
                raw.get("defaultOutputModes")
                or raw.get("default_output_modes"))
            or ("text/plain", "application/octet-stream"),
            skills=tuple(
                A2AAgentSkill.from_mapping(item)
                for item in (
                    skills_raw if isinstance(skills_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            security_schemes=tuple(sorted(
                str(key) for key in (
                    security_raw
                    if isinstance(security_raw, Mapping)
                    else {})
            )),
            update_modes=tuple(update_modes),
            card_digest=digest,
            signature=signature,
            signature_algorithm=signature_algorithm,
            issuer=issuer,
            trust_domain=trust_domain,
            fetched_at=time.time() if fetched_at is None else fetched_at,
            expires_at=expires_at,
            verified=verified,
            verification_method=verification_method,
            metadata=card_metadata,
        )

    def trust_evidence(self) -> RemoteAgentTrustEvidence:
        return RemoteAgentTrustEvidence(
            card_digest=self.card_digest,
            signature=self.signature,
            signature_algorithm=self.signature_algorithm,
            issuer=self.issuer,
            trust_domain=self.trust_domain,
            fetched_at=self.fetched_at,
            expires_at=self.expires_at,
            verified=self.verified,
            verification_method=self.verification_method,
        )

    def to_remote_descriptor(self) -> RemoteAgentDescriptor:
        skill_names = tuple(skill.name for skill in self.skills)
        communication_raw = self.metadata.get("communication_contract")
        return RemoteAgentDescriptor(
            agent_id=self.agent_id,
            name=self.name,
            version=self.version,
            protocol="a2a",
            endpoint=self.url,
            description=self.description,
            capabilities=tuple(dict.fromkeys((
                *self.capabilities, *skill_names))),
            input_modes=self.input_modes,
            output_modes=self.output_modes,
            auth_schemes=self.security_schemes,
            tenant_scope=self.trust_domain,
            healthy=self.trust_evidence().valid_at(),
            update_modes=self.update_modes,
            communication_contract=CommunicationContract.from_dict(
                communication_raw
                if isinstance(communication_raw, Mapping) else None),
            trust_evidence=self.trust_evidence(),
            metadata={
                **dict(self.metadata),
                "protocol_version": self.protocol_version,
                "skills": [skill.to_dict() for skill in self.skills],
            },
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "agent_id": self.agent_id,
            "name": self.name,
            "url": self.url,
            "version": self.version,
            "protocol_version": self.protocol_version,
            "description": self.description,
            "capabilities": list(self.capabilities),
            "input_modes": list(self.input_modes),
            "output_modes": list(self.output_modes),
            "skills": [skill.to_dict() for skill in self.skills],
            "security_schemes": list(self.security_schemes),
            "update_modes": [
                RemoteTaskUpdateMode(item).value
                for item in self.update_modes
            ],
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


@dataclass(frozen=True)
class A2AArtifact:
    artifact_id: str
    name: str = ""
    mime_type: str = "application/octet-stream"
    digest: str = ""
    uri: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "artifact_id", "name", "mime_type", "digest", "uri",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.artifact_id and not self.digest:
            raise ValueError("A2AArtifact 缺少 artifact/digest")
        object.__setattr__(
            self, "mime_type",
            self.mime_type or "application/octet-stream")
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "A2AArtifact":
        return cls(
            artifact_id=str(
                raw.get("artifactId") or raw.get("artifact_id") or ""),
            name=str(raw.get("name") or ""),
            mime_type=str(
                raw.get("mimeType") or raw.get("mediaType")
                or "application/octet-stream"),
            digest=str(
                raw.get("digest") or raw.get("sha256") or ""),
            uri=str(raw.get("uri") or ""),
            metadata=_mapping(raw.get("metadata")),
        )

    @property
    def content_addressed_id(self) -> str:
        if self.digest:
            return (
                self.digest
                if self.digest.startswith("sha256:")
                else f"sha256:{self.digest}"
            )
        return self.artifact_id

    def to_artifact_ref(
        self,
        *,
        task_id: str = "",
        session_id: str = "",
        creator: str = "",
    ) -> ArtifactRef:
        return ArtifactRef(
            artifact_id=self.content_addressed_id,
            digest=self.digest or self.content_addressed_id,
            media_type=self.mime_type,
            name=self.name,
            creator=creator,
            source="a2a",
            session_id=session_id,
            task_id=task_id,
            metadata={
                **dict(self.metadata),
                "a2a_artifact_id": self.artifact_id,
                "a2a_uri": self.uri,
            },
        )


@dataclass(frozen=True)
class A2AProtocolMessage:
    sequence: int
    kind: RemoteTaskEventKind | str
    task_id: str = ""
    context_id: str = ""
    status: RemoteTaskStatus | str | None = None
    text: str = ""
    artifacts: tuple[A2AArtifact, ...] = ()
    error_code: str = ""
    data: Mapping[str, object] = field(default_factory=dict)
    created_at: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "sequence", max(0, int(self.sequence)))
        object.__setattr__(self, "kind", RemoteTaskEventKind(self.kind))
        for name in ("task_id", "context_id", "text", "error_code"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if self.status is not None:
            object.__setattr__(
                self, "status", remote_task_status(self.status))
        object.__setattr__(self, "artifacts", tuple(self.artifacts))
        object.__setattr__(self, "data", _mapping(self.data))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
        *,
        sequence: int,
    ) -> "A2AProtocolMessage":
        kind_raw = str(
            raw.get("kind") or raw.get("type") or "message").lower()
        kind = {
            "status-update": RemoteTaskEventKind.STATUS,
            "status": RemoteTaskEventKind.STATUS,
            "progress": RemoteTaskEventKind.PROGRESS,
            "artifact-update": RemoteTaskEventKind.ARTIFACT,
            "artifact": RemoteTaskEventKind.ARTIFACT,
            "error": RemoteTaskEventKind.ERROR,
            "message": RemoteTaskEventKind.MESSAGE,
        }.get(kind_raw, RemoteTaskEventKind.MESSAGE)
        artifacts_raw = raw.get("artifacts")
        raw_status = raw.get("status")
        raw_state = raw.get("state")
        return cls(
            sequence=sequence,
            kind=kind,
            task_id=str(raw.get("taskId") or raw.get("task_id") or ""),
            context_id=str(
                raw.get("contextId") or raw.get("context_id") or ""),
            status=(
                raw_status if isinstance(raw_status, str)
                else raw_state if isinstance(raw_state, str) else None),
            text=str(
                raw.get("text") or raw.get("message") or ""),
            artifacts=tuple(
                A2AArtifact.from_mapping(item)
                for item in (
                    artifacts_raw if isinstance(artifacts_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            error_code=str(raw.get("errorCode") or raw.get("error_code") or ""),
            data=_mapping(raw.get("data")),
            created_at=float(str(raw.get("createdAt") or 0.0)),
        )


@dataclass(frozen=True)
class A2AProtocolTask:
    task_id: str
    context_id: str
    status: RemoteTaskStatus | str
    messages: tuple[A2AProtocolMessage, ...] = ()
    artifacts: tuple[A2AArtifact, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "task_id", str(self.task_id or "").strip())
        object.__setattr__(
            self, "context_id", str(self.context_id or "").strip())
        if not self.task_id:
            raise ValueError("A2AProtocolTask.task_id 不能为空")
        object.__setattr__(
            self, "status", remote_task_status(self.status))
        object.__setattr__(self, "messages", tuple(self.messages))
        object.__setattr__(self, "artifacts", tuple(self.artifacts))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "A2AProtocolTask":
        messages_raw = raw.get("messages")
        artifacts_raw = raw.get("artifacts")
        return cls(
            task_id=str(raw.get("id") or raw.get("taskId") or ""),
            context_id=str(
                raw.get("contextId") or raw.get("context_id") or ""),
            status=str(
                raw.get("status") or raw.get("state") or "unknown"),
            messages=tuple(
                A2AProtocolMessage.from_mapping(
                    item,
                    sequence=int(str(item.get("sequence") or index)),
                )
                for index, item in enumerate(
                    messages_raw if isinstance(messages_raw, list) else (),
                    start=1,
                )
                if isinstance(item, Mapping)
            ),
            artifacts=tuple(
                A2AArtifact.from_mapping(item)
                for item in (
                    artifacts_raw if isinstance(artifacts_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            metadata=_mapping(raw.get("metadata")),
            updated_at=float(str(
                raw.get("updatedAt") or raw.get("updated_at") or 0.0)),
        )


@dataclass(frozen=True)
class A2APushEnvelope:
    task_id: str
    context_id: str
    sequence: int
    nonce: str
    sent_at: float
    expires_at: float
    signature: str
    payload: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "task_id", "context_id", "nonce", "signature",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id or not self.nonce:
            raise ValueError("A2APushEnvelope 缺少 task/nonce")
        object.__setattr__(
            self, "sequence", max(0, int(self.sequence)))
        object.__setattr__(
            self, "sent_at", max(0.0, float(self.sent_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(self, "payload", _mapping(self.payload))

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "A2APushEnvelope":
        return cls(
            task_id=str(raw.get("taskId") or raw.get("task_id") or ""),
            context_id=str(
                raw.get("contextId") or raw.get("context_id") or ""),
            sequence=int(str(raw.get("sequence") or 0)),
            nonce=str(raw.get("nonce") or ""),
            sent_at=float(str(raw.get("sentAt") or 0.0)),
            expires_at=float(str(raw.get("expiresAt") or 0.0)),
            signature=str(raw.get("signature") or ""),
            payload=_mapping(raw.get("payload")),
        )

    def signature_payload(self) -> bytes:
        return json.dumps({
            "task_id": self.task_id,
            "context_id": self.context_id,
            "sequence": self.sequence,
            "nonce": self.nonce,
            "sent_at": self.sent_at,
            "expires_at": self.expires_at,
            "payload": dict(self.payload),
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8")


__all__ = [
    "A2AAgentCard",
    "A2AAgentSkill",
    "A2AArtifact",
    "A2AProtocolMessage",
    "A2AProtocolTask",
    "A2APushEnvelope",
]
