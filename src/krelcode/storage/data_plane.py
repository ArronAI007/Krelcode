"""Local catalog implementing stable cross-plane resource references."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from ..contracts.architecture import ResourceRef


class LocalDataPlaneCatalog:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._resources: dict[str, ResourceRef] = {}
        self._load()

    def put(self, resource: ResourceRef) -> ResourceRef:
        with self._lock:
            self._resources[resource.ref_id] = resource
            self._save()
            return resource

    def get(self, ref_id: str) -> ResourceRef | None:
        with self._lock:
            return self._resources.get(str(ref_id or ""))

    def list_for_task(self, task_id: str) -> tuple[ResourceRef, ...]:
        with self._lock:
            return tuple(sorted(
                (
                    item for item in self._resources.values()
                    if item.task_id == str(task_id or "")
                ),
                key=lambda item: item.created_at,
            ))

    def verify(self, ref_id: str) -> bool:
        resource = self.get(ref_id)
        if resource is None:
            return False
        raw_path = str(
            resource.metadata.get("local_path")
            or resource.uri.removeprefix("file://")
            or ""
        )
        if raw_path:
            path = Path(raw_path)
            if not path.exists():
                return False
            if path.is_file() and resource.digest:
                return _file_digest(path) == resource.digest
        return True

    def retain(self, ref_id: str, retention: str) -> ResourceRef | None:
        with self._lock:
            current = self._resources.get(ref_id)
            if current is None:
                return None
            updated = replace(current, retention=str(retention or ""))
            self._resources[ref_id] = updated
            self._save()
            return updated

    def delete(self, ref_id: str) -> bool:
        with self._lock:
            if self._resources.pop(str(ref_id or ""), None) is None:
                return False
            self._save()
            return True

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError):
            return
        resources = raw.get("resources") if isinstance(raw, Mapping) else None
        if not isinstance(resources, list):
            return
        for item in resources:
            if not isinstance(item, Mapping):
                continue
            try:
                ref = ResourceRef(
                    ref_id=str(item.get("ref_id") or ""),
                    kind=str(item.get("kind") or "other"),
                    stable_id=str(item.get("stable_id") or ""),
                    version=str(item.get("version") or ""),
                    generation=int(str(item.get("generation") or 0)),
                    digest=str(item.get("digest") or ""),
                    uri=str(item.get("uri") or ""),
                    task_id=str(item.get("task_id") or ""),
                    tenant_id=str(item.get("tenant_id") or ""),
                    owner_principal_id=str(
                        item.get("owner_principal_id") or ""),
                    storage_backend=str(
                        item.get("storage_backend") or ""),
                    content_type=str(item.get("content_type") or ""),
                    retention=str(item.get("retention") or ""),
                    access_scope=str(item.get("access_scope") or ""),
                    created_at=float(str(item.get("created_at") or 0.0)),
                    metadata=(
                        dict(item["metadata"])
                        if isinstance(item.get("metadata"), Mapping) else {}
                    ),
                )
            except (TypeError, ValueError):
                continue
            self._resources[ref.ref_id] = ref

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "version": 1,
                    "resources": [
                        item.to_dict()
                        for item in sorted(
                            self._resources.values(),
                            key=lambda value: value.created_at,
                        )
                    ],
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


__all__ = ["LocalDataPlaneCatalog"]
