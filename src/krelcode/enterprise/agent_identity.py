"""Persistent enterprise Agent identity lifecycle registry."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Mapping, Optional

from ..contracts.agent_identity_lifecycle import (
    AgentIdentityEvidence,
    AgentIdentityRecord,
    AgentIdentityStatus,
)


class AgentIdentityRegistry:
    """Register, pause, revoke and validate enterprise Agent identities."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._records: dict[str, AgentIdentityRecord] = {}
        self._load()

    def register(
        self,
        identity_id: str,
        *,
        tenant_id: str,
        owner_principal_id: str,
        display_name: str = "",
        expires_at: float = 0.0,
        labels: Mapping[str, object] | None = None,
    ) -> AgentIdentityRecord:
        normalized = str(identity_id or "").strip()
        with self._lock:
            existing = self._records.get(normalized)
            if existing is not None:
                if (
                    existing.tenant_id != tenant_id
                    or existing.owner_principal_id != owner_principal_id
                ):
                    raise ValueError(
                        f"Agent identity {normalized!r} 已注册给其他主体")
                return existing
            now = time.time()
            record = AgentIdentityRecord(
                identity_id=normalized,
                tenant_id=tenant_id,
                owner_principal_id=owner_principal_id,
                display_name=display_name,
                status=AgentIdentityStatus.ACTIVE,
                created_at=now,
                updated_at=now,
                expires_at=expires_at,
                labels=labels or {},
            )
            self._records[record.identity_id] = record
            self._save()
            return record

    def transition(
        self,
        identity_id: str,
        status: AgentIdentityStatus | str,
    ) -> AgentIdentityRecord:
        normalized = AgentIdentityStatus(status)
        with self._lock:
            current = self._require(identity_id)
            if (
                AgentIdentityStatus(current.status)
                is AgentIdentityStatus.REVOKED
                and normalized is not AgentIdentityStatus.REVOKED
            ):
                raise ValueError(
                    "revoked Agent identity 不能重新启用")
            updated = AgentIdentityRecord(
                identity_id=current.identity_id,
                tenant_id=current.tenant_id,
                owner_principal_id=current.owner_principal_id,
                display_name=current.display_name,
                status=normalized,
                created_at=current.created_at,
                updated_at=time.time(),
                expires_at=current.expires_at,
                labels=current.labels,
            )
            self._records[updated.identity_id] = updated
            self._save()
            return updated

    def pause(self, identity_id: str) -> AgentIdentityRecord:
        return self.transition(identity_id, AgentIdentityStatus.PAUSED)

    def revoke(self, identity_id: str) -> AgentIdentityRecord:
        return self.transition(identity_id, AgentIdentityStatus.REVOKED)

    def activate(self, identity_id: str) -> AgentIdentityRecord:
        return self.transition(identity_id, AgentIdentityStatus.ACTIVE)

    def transfer_owner(
        self,
        identity_id: str,
        *,
        tenant_id: str,
        owner_principal_id: str,
    ) -> AgentIdentityRecord:
        with self._lock:
            current = self._require(identity_id)
            if AgentIdentityStatus(current.status) is (
                AgentIdentityStatus.REVOKED
            ):
                raise ValueError("revoked Agent identity 不能转移负责人")
            updated = AgentIdentityRecord(
                identity_id=current.identity_id,
                tenant_id=tenant_id,
                owner_principal_id=owner_principal_id,
                display_name=current.display_name,
                status=current.status,
                created_at=current.created_at,
                updated_at=time.time(),
                expires_at=current.expires_at,
                labels=current.labels,
            )
            self._records[updated.identity_id] = updated
            self._save()
            return updated

    def get(self, identity_id: str) -> Optional[AgentIdentityRecord]:
        with self._lock:
            return self._records.get(str(identity_id or "").strip())

    def list(self) -> tuple[AgentIdentityRecord, ...]:
        with self._lock:
            return tuple(sorted(
                self._records.values(),
                key=lambda item: item.identity_id,
            ))

    def evidence(
        self,
        identity_id: str,
        *,
        tenant_id: str = "",
        principal_id: str = "",
        require_owner_match: bool = False,
    ) -> AgentIdentityEvidence:
        with self._lock:
            record = self._records.get(str(identity_id or "").strip())
            digest = self._digest()
        if record is None:
            return AgentIdentityEvidence(
                identity_id=identity_id,
                valid=False,
                reason="agent identity is not registered",
                registry_digest=digest,
            )
        status = AgentIdentityStatus(record.status)
        reason = ""
        if status is AgentIdentityStatus.REVOKED:
            reason = "agent identity is revoked"
        elif status is AgentIdentityStatus.PAUSED:
            reason = "agent identity is paused"
        elif record.expired:
            reason = "agent identity is expired"
        elif tenant_id and record.tenant_id != tenant_id:
            reason = "agent identity tenant mismatch"
        elif (
            require_owner_match
            and principal_id
            and record.owner_principal_id != principal_id
        ):
            reason = "agent identity owner mismatch"
        return AgentIdentityEvidence(
            identity_id=record.identity_id,
            tenant_id=record.tenant_id,
            owner_principal_id=record.owner_principal_id,
            status=status.value,
            valid=not reason,
            reason=reason,
            registry_digest=digest,
        )

    def _require(self, identity_id: str) -> AgentIdentityRecord:
        record = self._records.get(str(identity_id or "").strip())
        if record is None:
            raise KeyError(f"未找到 Agent identity: {identity_id}")
        return record

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        values = raw.get("identities") if isinstance(raw, Mapping) else None
        if not isinstance(values, list):
            return
        for item in values:
            if not isinstance(item, Mapping):
                continue
            try:
                record = AgentIdentityRecord.from_dict(item)
            except (TypeError, ValueError):
                continue
            self._records[record.identity_id] = record

    def _save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.tmp")
        payload = {
            "schema_version": 1,
            "identities": [
                self._records[key].to_dict()
                for key in sorted(self._records)
            ],
        }
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ) + "\n"
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _digest(self) -> str:
        payload = [
            item.to_dict() for item in sorted(
                self._records.values(),
                key=lambda record: record.identity_id,
            )
        ]
        return hashlib.sha256(json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()


__all__ = ["AgentIdentityRegistry"]
