"""Tenant registry for the team control plane.

Tenants own a tool-catalog policy and authenticate with an opaque bearer token.
This is a control-plane tenancy boundary; workspace/task execution isolation is
owned by the runtime factory and is intentionally not guessed here.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping

from .paths import atomic_write_json, read_json

ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"
ROLE_VIEWER = "viewer"
ROLES = frozenset({ROLE_ADMIN, ROLE_MEMBER, ROLE_VIEWER})


def _as_float(value: object) -> float:
    if not isinstance(value, (int, float, str)):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TenantToolPolicy:
    profile: str = "team"
    packs: tuple[str, ...] = ()
    allowlist: tuple[str, ...] = ()
    denylist: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "profile": self.profile,
            "packs": list(self.packs),
            "allowlist": list(self.allowlist),
            "denylist": list(self.denylist),
        }

    @classmethod
    def from_mapping(cls, raw: object) -> "TenantToolPolicy":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            profile=str(value.get("profile") or "team"),
            packs=tuple(str(item) for item in value.get("packs") or ()),
            allowlist=tuple(str(item) for item in value.get("allowlist") or ()),
            denylist=tuple(str(item) for item in value.get("denylist") or ()),
        )


@dataclass(frozen=True)
class TenantRecord:
    id: str
    name: str
    token_hash: str
    role: str
    enabled: bool
    created_at: float
    workspace_root: str = ""
    sandbox_backend: str = ""
    sandbox_network: bool | None = None
    no_sandbox: bool = False
    credential_prefix: str = ""
    trust_store_path: str = ""
    policy: TenantToolPolicy = field(default_factory=TenantToolPolicy)

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "role": self.role,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "workspace_root": self.workspace_root,
            "sandbox_backend": self.sandbox_backend,
            "sandbox_network": self.sandbox_network,
            "no_sandbox": self.no_sandbox,
            "credential_prefix": self.credential_prefix,
            "trust_store_path": self.trust_store_path,
            "policy": self.policy.as_dict(),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TenantRecord":
        tenant_id = str(raw.get("id") or "")
        prefix = str(raw.get("credential_prefix") or "")
        if not prefix and tenant_id:
            prefix = f"KRELCODE_TENANT_{tenant_id.upper()}_"
        return cls(
            id=tenant_id,
            name=str(raw.get("name") or ""),
            token_hash=str(raw.get("token_hash") or ""),
            role=str(raw.get("role") or ROLE_MEMBER),
            enabled=bool(raw.get("enabled", True)),
            created_at=_as_float(raw.get("created_at")),
            workspace_root=str(raw.get("workspace_root") or ""),
            sandbox_backend=str(raw.get("sandbox_backend") or ""),
            sandbox_network=(
                bool(raw["sandbox_network"])
                if isinstance(raw.get("sandbox_network"), bool) else None
            ),
            no_sandbox=bool(raw.get("no_sandbox", False)),
            credential_prefix=prefix,
            trust_store_path=str(raw.get("trust_store_path") or ""),
            policy=TenantToolPolicy.from_mapping(raw.get("policy")),
        )


class TenantStore:
    """Thread-safe, atomic registry of tenants and their tool policies."""

    def __init__(self, path: Path, *, workspace_root: Path | None = None) -> None:
        self.path = Path(path)
        self.workspaces_root = (
            Path(workspace_root) if workspace_root is not None
            else self.path.parent / "tenant-workspaces"
        )
        self._lock = threading.RLock()
        self.audit_log_path = self.path.parent / "control-audit.jsonl"
        self.audit_max_entries = 10_000
        self._records: dict[str, TenantRecord] = {}
        self._audit: list[dict[str, object]] = []
        self._load()

    def _load(self) -> None:
        raw = read_json(self.path)
        if not isinstance(raw, Mapping):
            return
        values = raw.get("tenants")
        if not isinstance(values, list):
            return
        for item in values:
            if not isinstance(item, Mapping):
                continue
            record = TenantRecord.from_dict(item)
            if record.id:
                self._records[record.id] = record
        audit = raw.get("audit")
        if isinstance(audit, list):
            self._audit = [
                dict(item) for item in audit if isinstance(item, Mapping)
            ][-1_000:]

    def _save(self) -> None:
        atomic_write_json(self.path, {
            "schema_version": 1,
            "tenants": [item.as_dict() for item in self._records.values()],
            "audit": self._audit[-1_000:],
        })

    def _append_audit(
        self,
        action: str,
        *,
        tenant_id: str,
        actor: str,
        detail: Mapping[str, object] | None = None,
    ) -> None:
        record = {
            "action": action,
            "tenant_id": tenant_id,
            "actor": actor,
            "timestamp": time.time(),
            "detail": dict(detail or {}),
        }
        self._audit.append(record)
        try:
            self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            if os.name == "posix":
                os.chmod(self.audit_log_path, 0o600)
            lines = self.audit_log_path.read_text(
                encoding="utf-8").splitlines()
            if len(lines) > self.audit_max_entries:
                self.audit_log_path.write_text(
                    "\n".join(lines[-self.audit_max_entries:]) + "\n",
                    encoding="utf-8")
        except OSError:
            pass

    def audit(self, *, limit: int = 100) -> tuple[dict[str, object], ...]:
        selected = max(1, min(int(limit), self.audit_max_entries))
        with self._lock:
            records: list[dict[str, object]] = []
            try:
                lines = self.audit_log_path.read_text(
                    encoding="utf-8").splitlines()
            except OSError:
                lines = []
            for line in lines[-selected:]:
                try:
                    item = json.loads(line)
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if isinstance(item, dict):
                    records.append(item)
            if not records:
                records = list(self._audit[-selected:])
            return tuple(reversed(records))

    def export_audit(self, path: Path) -> int:
        """Export the bounded long-term audit log to a caller-owned path."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            try:
                lines = self.audit_log_path.read_text(
                    encoding="utf-8").splitlines()
            except OSError:
                lines = [
                    json.dumps(item, ensure_ascii=False)
                    for item in self._audit
                ]
        target.write_text("\n".join(lines) + ("\n" if lines else ""),
                          encoding="utf-8")
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        return len(lines)

    def create(
        self,
        name: str,
        *,
        role: str = ROLE_MEMBER,
        policy: TenantToolPolicy | None = None,
        sandbox_backend: str = "",
        sandbox_network: bool | None = None,
        no_sandbox: bool = False,
    ) -> tuple[TenantRecord, str]:
        label = str(name or "").strip()
        if not label:
            raise ValueError("tenant name 不能为空")
        selected_role = str(role or ROLE_MEMBER)
        if selected_role not in ROLES:
            raise ValueError(f"未知 tenant role: {selected_role}")
        token = secrets.token_urlsafe(32)
        tenant_id = f"tenant-{secrets.token_hex(8)}"
        workspace = self.workspaces_root / tenant_id / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        record = TenantRecord(
            id=tenant_id,
            name=label,
            token_hash=_token_hash(token),
            role=selected_role,
            enabled=True,
            created_at=time.time(),
            workspace_root=str(workspace),
            sandbox_backend=str(sandbox_backend or ""),
            sandbox_network=sandbox_network,
            no_sandbox=bool(no_sandbox),
            credential_prefix=f"KRELCODE_TENANT_{tenant_id.upper()}_",
            trust_store_path=str(
                self.workspaces_root / tenant_id / "tool-definitions.json"),
            policy=policy or TenantToolPolicy(),
        )
        with self._lock:
            self._records[record.id] = record
            self._append_audit(
                "tenant.create", tenant_id=record.id, actor="instance-admin",
                detail={"name": record.name, "role": record.role},
            )
            self._save()
        return record, token

    def authenticate(self, token: str) -> TenantRecord | None:
        digest = _token_hash(token)
        with self._lock:
            for record in self._records.values():
                if record.enabled and secrets.compare_digest(
                        record.token_hash, digest):
                    return record
        return None

    def get(self, tenant_id: str) -> TenantRecord | None:
        with self._lock:
            return self._records.get(str(tenant_id or ""))

    def list(self) -> tuple[TenantRecord, ...]:
        with self._lock:
            return tuple(sorted(self._records.values(), key=lambda item: item.id))

    def rotate(self, tenant_id: str) -> tuple[TenantRecord, str]:
        token = secrets.token_urlsafe(32)
        with self._lock:
            record = self._records.get(str(tenant_id or ""))
            if record is None:
                raise KeyError(f"未知 tenant: {tenant_id}")
            updated = TenantRecord(
                id=record.id,
                name=record.name,
                token_hash=_token_hash(token),
                role=record.role,
                enabled=record.enabled,
                created_at=record.created_at,
                workspace_root=record.workspace_root,
                sandbox_backend=record.sandbox_backend,
                sandbox_network=record.sandbox_network,
                no_sandbox=record.no_sandbox,
                credential_prefix=record.credential_prefix,
                trust_store_path=record.trust_store_path,
                policy=record.policy,
            )
            self._records[record.id] = updated
            self._append_audit("tenant.rotate", tenant_id=record.id, actor="instance-admin")
            self._save()
        return updated, token

    def set_policy(
        self,
        tenant_id: str,
        policy: TenantToolPolicy,
        *,
        actor: str = "instance-admin",
    ) -> TenantRecord:
        with self._lock:
            record = self._records.get(str(tenant_id or ""))
            if record is None:
                raise KeyError(f"未知 tenant: {tenant_id}")
            updated = TenantRecord(
                id=record.id,
                name=record.name,
                token_hash=record.token_hash,
                role=record.role,
                enabled=record.enabled,
                created_at=record.created_at,
                workspace_root=record.workspace_root,
                sandbox_backend=record.sandbox_backend,
                sandbox_network=record.sandbox_network,
                no_sandbox=record.no_sandbox,
                credential_prefix=record.credential_prefix,
                trust_store_path=record.trust_store_path,
                policy=policy,
            )
            self._records[record.id] = updated
            self._append_audit(
                "tenant.policy.set", tenant_id=record.id, actor=actor,
                detail={"policy": policy.as_dict()},
            )
            self._save()
            return updated

    def disable(self, tenant_id: str, *, actor: str = "instance-admin") -> TenantRecord:
        with self._lock:
            record = self._records.get(str(tenant_id or ""))
            if record is None:
                raise KeyError(f"未知 tenant: {tenant_id}")
            updated = TenantRecord(
                id=record.id,
                name=record.name,
                token_hash=record.token_hash,
                role=record.role,
                enabled=False,
                created_at=record.created_at,
                workspace_root=record.workspace_root,
                sandbox_backend=record.sandbox_backend,
                sandbox_network=record.sandbox_network,
                no_sandbox=record.no_sandbox,
                credential_prefix=record.credential_prefix,
                trust_store_path=record.trust_store_path,
                policy=record.policy,
            )
            self._records[record.id] = updated
            self._append_audit("tenant.disable", tenant_id=record.id, actor=actor)
            self._save()
            return updated


__all__ = [
    "ROLE_ADMIN",
    "ROLE_MEMBER",
    "ROLE_VIEWER",
    "ROLES",
    "TenantRecord",
    "TenantStore",
    "TenantToolPolicy",
]
