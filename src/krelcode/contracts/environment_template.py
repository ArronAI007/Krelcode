"""Versioned Environment Template manifests and registry contracts."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence

from .environment_models import EnvironmentContract, EnvironmentImage


class EnvironmentTemplateStatus(str, Enum):
    DRAFT = "draft"
    TESTED = "tested"
    PUBLISHED = "published"
    DEPRECATED = "deprecated"


@dataclass(frozen=True)
class EnvironmentTemplateManifest:
    """Immutable, versioned definition of a reusable Environment start point."""

    template_id: str
    version: str
    contract: EnvironmentContract
    owner: str = ""
    description: str = ""
    status: EnvironmentTemplateStatus | str = (
        EnvironmentTemplateStatus.DRAFT)
    image_digest: str = ""
    os: str = ""
    architecture: str = ""
    dependency_lock_digest: str = ""
    setup_steps: tuple[str, ...] = ()
    startup_commands: tuple[str, ...] = ()
    readiness_probe_version: str = ""
    supported_agent_versions: tuple[str, ...] = ()
    supported_harness_versions: tuple[str, ...] = ()
    test_cases: tuple[str, ...] = ()
    conformance: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    published_at: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "template_id", "version", "owner", "description",
            "image_digest", "os", "architecture", "dependency_lock_digest",
            "readiness_probe_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.template_id or not self.version:
            raise ValueError("EnvironmentTemplateManifest 缺少 id/version")
        if not isinstance(self.contract, EnvironmentContract):
            raise TypeError("EnvironmentTemplateManifest.contract 类型错误")
        object.__setattr__(
            self, "status", EnvironmentTemplateStatus(self.status))
        for name in (
            "setup_steps", "startup_commands", "supported_agent_versions",
            "supported_harness_versions", "test_cases",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(
            self, "conformance", MappingProxyType(dict(self.conformance)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "published_at", max(0.0, float(self.published_at)))
        if not self.image_digest:
            object.__setattr__(
                self,
                "image_digest",
                self.contract.image.digest or self.image.digest,
            )
        if not self.os:
            object.__setattr__(self, "os", self.contract.image.os)
        if not self.architecture:
            object.__setattr__(
                self, "architecture", self.contract.image.architecture)

    @property
    def image(self) -> EnvironmentImage:
        return self.contract.image

    @property
    def versioned_id(self) -> str:
        return f"{self.template_id}@{self.version}"

    @property
    def digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    def publish(self, *, published_at: float | None = None) -> "EnvironmentTemplateManifest":
        if self.status is EnvironmentTemplateStatus.PUBLISHED:
            return self
        if self.status is EnvironmentTemplateStatus.DEPRECATED:
            raise ValueError("已废弃 Environment Template 不能重新发布")
        errors = self.publish_errors()
        if errors:
            raise ValueError(
                "Environment Template 不满足发布条件: "
                + "; ".join(errors))
        timestamp = time.time() if published_at is None else float(published_at)
        return replace(
            self,
            status=EnvironmentTemplateStatus.PUBLISHED,
            published_at=max(timestamp, self.created_at),
        )

    def publish_errors(self) -> tuple[str, ...]:
        errors: list[str] = []
        if not self.test_cases:
            errors.append("缺少 test_cases")
        if self.conformance.get("passed") is not True:
            errors.append("conformance 未通过")
        if self.contract.digest != self.metadata.get(
            "contract_digest", self.contract.digest
        ):
            errors.append("contract_digest 不匹配")
        if self.image_digest and self.image.digest and (
            self.image_digest != self.image.digest
        ):
            errors.append("image_digest 不匹配")
        return tuple(errors)

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "template_id": self.template_id,
            "version": self.version,
            "versioned_id": self.versioned_id,
            "owner": self.owner,
            "description": self.description,
            "status": EnvironmentTemplateStatus(self.status).value,
            "contract": self.contract.to_dict(),
            "contract_digest": self.contract.digest,
            "image_digest": self.image_digest,
            "os": self.os,
            "architecture": self.architecture,
            "dependency_lock_digest": self.dependency_lock_digest,
            "setup_steps": list(self.setup_steps),
            "startup_commands": list(self.startup_commands),
            "readiness_probe_version": self.readiness_probe_version,
            "supported_agent_versions": list(
                self.supported_agent_versions),
            "supported_harness_versions": list(
                self.supported_harness_versions),
            "test_cases": list(self.test_cases),
            "conformance": dict(self.conformance),
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "published_at": self.published_at,
        }
        if include_digest:
            payload["digest"] = self.digest
        return payload

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "EnvironmentTemplateManifest":
        contract_raw = raw.get("contract")
        if not isinstance(contract_raw, Mapping):
            raise ValueError("Environment Template.contract 缺失")
        return cls(
            template_id=str(raw.get("template_id") or ""),
            version=str(raw.get("version") or ""),
            contract=EnvironmentContract.from_mapping(contract_raw),
            owner=str(raw.get("owner") or ""),
            description=str(raw.get("description") or ""),
            status=str(
                raw.get("status") or EnvironmentTemplateStatus.DRAFT.value),
            image_digest=str(raw.get("image_digest") or ""),
            os=str(raw.get("os") or ""),
            architecture=str(raw.get("architecture") or ""),
            dependency_lock_digest=str(
                raw.get("dependency_lock_digest") or ""),
            setup_steps=_strings(raw.get("setup_steps")),
            startup_commands=_strings(raw.get("startup_commands")),
            readiness_probe_version=str(
                raw.get("readiness_probe_version") or ""),
            supported_agent_versions=_strings(
                raw.get("supported_agent_versions")),
            supported_harness_versions=_strings(
                raw.get("supported_harness_versions")),
            test_cases=_strings(raw.get("test_cases")),
            conformance=_mapping(raw.get("conformance")),
            metadata=_mapping(raw.get("metadata")),
            created_at=_float(raw.get("created_at"), time.time()),
            published_at=_float(raw.get("published_at"), 0.0),
        )


class EnvironmentTemplateRegistryPort(Protocol):
    def put(self, manifest: EnvironmentTemplateManifest) -> EnvironmentTemplateManifest: ...

    def get(
        self,
        template_id: str,
        version: str = "",
    ) -> EnvironmentTemplateManifest | None: ...

    def list(
        self,
        template_id: str = "",
    ) -> tuple[EnvironmentTemplateManifest, ...]: ...

    def publish(
        self,
        template_id: str,
        version: str,
    ) -> EnvironmentTemplateManifest: ...

    def deprecate(
        self,
        template_id: str,
        version: str,
    ) -> EnvironmentTemplateManifest: ...

    def rollback(
        self,
        template_id: str,
        version: str,
    ) -> EnvironmentTemplateManifest: ...


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, Sequence) and not isinstance(
        value, (bytes, bytearray)
    ):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values if (text := str(item).strip())))


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "EnvironmentTemplateManifest",
    "EnvironmentTemplateRegistryPort",
    "EnvironmentTemplateStatus",
]
