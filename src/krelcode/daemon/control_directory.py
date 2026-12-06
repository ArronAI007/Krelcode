"""Server-side tenant selector for a multi-tenant Web control panel."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from .client_transport import DaemonClient
from .control_client import DaemonToolControlClient


class TenantTokenStore:
    """Local-only token map for WebUI; never sent to the browser by list APIs."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._tokens: Dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        values = raw.get("tokens") if isinstance(raw, Mapping) else None
        if isinstance(values, Mapping):
            self._tokens = {
                str(key): str(value) for key, value in values.items()
            }

    def get(self, tenant_id: str) -> str:
        return self._tokens.get(str(tenant_id or ""), "")

    def set(self, tenant_id: str, token: str) -> None:
        self._tokens[str(tenant_id)] = str(token)
        self._save()

    def remove(self, tenant_id: str) -> None:
        self._tokens.pop(str(tenant_id or ""), None)
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"schema_version": 1, "tokens": self._tokens},
            ensure_ascii=False, indent=2,
        ) + "\n"
        fd, temporary = tempfile.mkstemp(
            prefix=f".{self.path.name}.", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        finally:
            try:
                os.unlink(temporary)
            except OSError:
                pass


class TenantControlDirectory:
    """Resolve one daemon control client per tenant for the local Web UI."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        token_path: Optional[Path] = None,
        admin_token: Optional[str] = None,
        admin_client: Any = None,
    ) -> None:
        self.workspace_root = Path(workspace_root)
        self.tokens = TenantTokenStore(
            token_path or self.workspace_root / ".krelcode" / "daemon"
            / "webui-tenant-tokens.json")
        self.admin = admin_client or DaemonClient(
            self.workspace_root, auth_token=admin_token)
        self._controls: Dict[str, DaemonToolControlClient] = {}

    def list_tenants(self) -> tuple[Mapping[str, object], ...]:
        payload = self.admin.control_request_sync("tenant.list")
        values = payload.get("tenants") if isinstance(payload, Mapping) else ()
        rows: list[Mapping[str, object]] = []
        for item in values if isinstance(values, list) else ():
            if not isinstance(item, Mapping):
                continue
            tenant_id = str(item.get("id") or "")
            if not tenant_id:
                continue
            rows.append({
                **dict(item),
                "has_token": bool(self.tokens.get(tenant_id)),
            })
        return tuple(rows)

    def control(self, tenant_id: str) -> Optional[DaemonToolControlClient]:
        key = str(tenant_id or "")
        if not key:
            return None
        existing = self._controls.get(key)
        if existing is not None:
            return existing
        token = self.tokens.get(key)
        if not token:
            return None
        control = DaemonToolControlClient(self.workspace_root, token)
        self._controls[key] = control
        return control

    def audit(self, *, limit: int = 100) -> tuple[Mapping[str, object], ...]:
        payload = self.admin.control_request_sync(
            "tenant.audit", {"limit": max(1, min(int(limit), 1_000))})
        values = payload.get("audit") if isinstance(payload, Mapping) else ()
        return tuple(
            dict(item) for item in values if isinstance(item, Mapping)
        ) if isinstance(values, list) else ()

    def default_tenant(self) -> str:
        rows = self.list_tenants()
        return str(rows[0].get("id") or "") if rows else ""

    def create(self, name: str, *, role: str = "member") -> Dict[str, object]:
        payload = self.admin.control_request_sync(
            "tenant.create", {"name": name, "role": role})
        tenant = payload.get("tenant") if isinstance(payload, Mapping) else {}
        token = str(payload.get("token") or "")
        tenant_id = str(tenant.get("id") or "") if isinstance(tenant, Mapping) else ""
        if tenant_id and token:
            self.tokens.set(tenant_id, token)
        return dict(payload)

    def rotate(self, tenant_id: str) -> Dict[str, object]:
        payload = self.admin.control_request_sync(
            "tenant.rotate", {"tenant_id": tenant_id})
        token = str(payload.get("token") or "")
        if tenant_id and token:
            self.tokens.set(tenant_id, token)
            self._controls.pop(tenant_id, None)
        return dict(payload)


__all__ = ["TenantControlDirectory", "TenantTokenStore"]
