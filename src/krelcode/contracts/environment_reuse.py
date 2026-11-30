"""Reuse tickets, ownership checks and cleanup certificates."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Protocol

from .environment_runtime import ResetMode


@dataclass(frozen=True)
class EnvironmentReuseTicket:
    ticket_id: str
    template_id: str
    template_version: str
    template_digest: str
    contract_digest: str
    workspace_id: str
    task_id: str
    tenant_id: str = ""
    principal_id: str = ""
    project_id: str = ""
    rollout_id: str = ""
    base_snapshot_id: str = ""
    base_snapshot_digest: str = ""
    reset_mode: ResetMode | str = ResetMode.SNAPSHOT_RESTORE
    reset_generation: int = 0
    cleanup_policy: Mapping[str, object] = field(default_factory=dict)
    external_state_policy_digest: str = ""
    readiness_probe_version: str = ""
    issued_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "ticket_id",
            str(self.ticket_id or f"reuse-{uuid.uuid4().hex[:16]}").strip(),
        )
        for name in (
            "ticket_id", "template_id", "template_version",
            "template_digest", "contract_digest", "workspace_id", "task_id",
            "tenant_id", "principal_id", "project_id", "rollout_id",
            "base_snapshot_id", "base_snapshot_digest",
            "external_state_policy_digest", "readiness_probe_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.template_id,
            self.template_version,
            self.template_digest,
            self.contract_digest,
            self.workspace_id,
            self.task_id,
            self.tenant_id,
            self.principal_id,
            self.project_id,
        )):
            raise ValueError(
                "EnvironmentReuseTicket 缺少 template/workspace/task/"
                "tenant/principal/project 绑定")
        object.__setattr__(self, "reset_mode", ResetMode(self.reset_mode))
        object.__setattr__(
            self, "reset_generation",
            max(0, int(self.reset_generation)),
        )
        object.__setattr__(
            self,
            "cleanup_policy",
            MappingProxyType(dict(self.cleanup_policy)),
        )
        object.__setattr__(
            self, "issued_at", max(0.0, float(self.issued_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        if self.expires_at <= self.issued_at:
            raise ValueError(
                "EnvironmentReuseTicket.expires_at 必须晚于 issued_at")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def expired(self) -> bool:
        return self.expires_at > 0 and time.time() >= self.expires_at

    @property
    def binding_digest(self) -> str:
        return _digest(self.to_dict(include_digest=False))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "ticket_id": self.ticket_id,
            "template_id": self.template_id,
            "template_version": self.template_version,
            "template_digest": self.template_digest,
            "contract_digest": self.contract_digest,
            "workspace_id": self.workspace_id,
            "task_id": self.task_id,
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "project_id": self.project_id,
            "rollout_id": self.rollout_id,
            "base_snapshot_id": self.base_snapshot_id,
            "base_snapshot_digest": self.base_snapshot_digest,
            "reset_mode": ResetMode(self.reset_mode).value,
            "reset_generation": self.reset_generation,
            "cleanup_policy": dict(self.cleanup_policy),
            "external_state_policy_digest": (
                self.external_state_policy_digest),
            "readiness_probe_version": self.readiness_probe_version,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "metadata": dict(self.metadata),
        }
        if include_digest:
            payload["binding_digest"] = self.binding_digest
        return payload

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "EnvironmentReuseTicket":
        return cls(
            ticket_id=str(raw.get("ticket_id") or ""),
            template_id=str(raw.get("template_id") or ""),
            template_version=str(raw.get("template_version") or ""),
            template_digest=str(raw.get("template_digest") or ""),
            contract_digest=str(raw.get("contract_digest") or ""),
            workspace_id=str(raw.get("workspace_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            principal_id=str(raw.get("principal_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            rollout_id=str(raw.get("rollout_id") or ""),
            base_snapshot_id=str(raw.get("base_snapshot_id") or ""),
            base_snapshot_digest=str(raw.get("base_snapshot_digest") or ""),
            reset_mode=str(raw.get("reset_mode") or "snapshot_restore"),
            reset_generation=int(str(raw.get("reset_generation") or 0)),
            cleanup_policy=_mapping(raw.get("cleanup_policy")),
            external_state_policy_digest=str(
                raw.get("external_state_policy_digest") or ""),
            readiness_probe_version=str(
                raw.get("readiness_probe_version") or ""),
            issued_at=_float(raw.get("issued_at"), time.time()),
            expires_at=_float(raw.get("expires_at"), 0.0),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class EnvironmentCleanupCertificate:
    certificate_id: str
    environment_id: str
    template_id: str
    template_version: str
    template_digest: str
    workspace_id: str
    task_id: str
    workspace_reset_digest: str = ""
    dependency_lock_digest: str = ""
    base_snapshot_id: str = ""
    base_snapshot_digest: str = ""
    reset_generation: int = 0
    processes_closed: bool = False
    secrets_revoked: bool = False
    artifacts_transferred: bool = False
    external_state_reset: bool = False
    workspace_manifest_valid: bool = False
    readiness_passed: bool = False
    mounts_unmounted: bool = False
    network_rules_cleared: bool = False
    browser_state_cleared: bool = False
    credentials_rebound: bool = False
    user_data_absent: bool = False
    shared_cache_sanitized: bool = False
    isolation_attestation_digest: str = ""
    runtime_profile_digest: str = ""
    unconfirmed_side_effects: tuple[str, ...] = ()
    cleanup_errors: tuple[str, ...] = ()
    issued_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "certificate_id",
            str(
                self.certificate_id
                or f"cleanup-{uuid.uuid4().hex[:16]}"
            ).strip(),
        )
        for name in (
            "certificate_id", "environment_id", "template_id",
            "template_version", "template_digest", "workspace_id",
            "task_id", "dependency_lock_digest",
            "workspace_reset_digest", "base_snapshot_id",
            "base_snapshot_digest", "isolation_attestation_digest",
            "runtime_profile_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.certificate_id or not self.workspace_id:
            raise ValueError("EnvironmentCleanupCertificate 缺少 id/workspace")
        object.__setattr__(
            self, "reset_generation",
            max(0, int(self.reset_generation)),
        )
        for name in (
            "processes_closed", "secrets_revoked",
            "artifacts_transferred", "external_state_reset",
            "workspace_manifest_valid", "readiness_passed",
            "mounts_unmounted", "network_rules_cleared",
            "browser_state_cleared", "credentials_rebound",
            "user_data_absent", "shared_cache_sanitized",
        ):
            object.__setattr__(
                self, name, bool(getattr(self, name)))
        object.__setattr__(
            self,
            "unconfirmed_side_effects",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.unconfirmed_side_effects
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "cleanup_errors",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.cleanup_errors
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "issued_at", max(0.0, float(self.issued_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def expired(self) -> bool:
        return self.expires_at > 0 and time.time() >= self.expires_at

    @property
    def reusable(self) -> bool:
        return (
            not self.expired
            and not self.cleanup_errors
            and not self.unconfirmed_side_effects
            and bool(self.environment_id)
            and bool(self.template_id)
            and bool(self.template_version)
            and bool(self.template_digest)
            and bool(self.workspace_id)
            and bool(self.task_id)
            and self.processes_closed
            and self.secrets_revoked
            and self.artifacts_transferred
            and self.external_state_reset
            and self.workspace_manifest_valid
            and self.readiness_passed
            and self.mounts_unmounted
            and self.network_rules_cleared
            and self.browser_state_cleared
            and self.credentials_rebound
            and self.user_data_absent
            and self.shared_cache_sanitized
            and bool(self.workspace_reset_digest)
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "certificate_id": self.certificate_id,
            "environment_id": self.environment_id,
            "template_id": self.template_id,
            "template_version": self.template_version,
            "template_digest": self.template_digest,
            "workspace_id": self.workspace_id,
            "task_id": self.task_id,
            "workspace_reset_digest": self.workspace_reset_digest,
            "dependency_lock_digest": self.dependency_lock_digest,
            "base_snapshot_id": self.base_snapshot_id,
            "base_snapshot_digest": self.base_snapshot_digest,
            "reset_generation": self.reset_generation,
            "processes_closed": self.processes_closed,
            "secrets_revoked": self.secrets_revoked,
            "artifacts_transferred": self.artifacts_transferred,
            "external_state_reset": self.external_state_reset,
            "workspace_manifest_valid": self.workspace_manifest_valid,
            "readiness_passed": self.readiness_passed,
            "mounts_unmounted": self.mounts_unmounted,
            "network_rules_cleared": self.network_rules_cleared,
            "browser_state_cleared": self.browser_state_cleared,
            "credentials_rebound": self.credentials_rebound,
            "user_data_absent": self.user_data_absent,
            "shared_cache_sanitized": self.shared_cache_sanitized,
            "isolation_attestation_digest": (
                self.isolation_attestation_digest),
            "runtime_profile_digest": self.runtime_profile_digest,
            "unconfirmed_side_effects": list(
                self.unconfirmed_side_effects),
            "reusable": self.reusable,
            "cleanup_errors": list(self.cleanup_errors),
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "metadata": dict(self.metadata),
        }


class EnvironmentOwnershipPort(Protocol):
    def verify_environment_ownership(
        self,
        ticket: EnvironmentReuseTicket,
    ) -> tuple[bool, str]: ...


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
    "EnvironmentCleanupCertificate",
    "EnvironmentOwnershipPort",
    "EnvironmentReuseTicket",
]
