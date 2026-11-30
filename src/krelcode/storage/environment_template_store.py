"""Durable local registry for immutable Environment Template versions."""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator, Mapping

from ..contracts.environment_template import (
    EnvironmentTemplateManifest,
    EnvironmentTemplateStatus,
)


class EnvironmentTemplateRegistryError(RuntimeError):
    pass


class EnvironmentTemplateNotFound(EnvironmentTemplateRegistryError):
    pass


class LocalEnvironmentTemplateRegistry:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._manifests: dict[tuple[str, str], EnvironmentTemplateManifest] = {}
        self._active: dict[str, str] = {}
        self._load()

    def put(
        self,
        manifest: EnvironmentTemplateManifest,
    ) -> EnvironmentTemplateManifest:
        with self._lock, self._file_lock():
            self._reload()
            key = (manifest.template_id, manifest.version)
            existing = self._manifests.get(key)
            if (
                existing is not None
                and existing.status in {
                    EnvironmentTemplateStatus.PUBLISHED,
                    EnvironmentTemplateStatus.DEPRECATED,
                }
                and existing.digest != manifest.digest
            ):
                raise EnvironmentTemplateRegistryError(
                    "已发布 Environment Template 不可原地修改: "
                    f"{manifest.versioned_id}")
            self._manifests[key] = manifest
            self._save()
            return manifest

    def get(
        self,
        template_id: str,
        version: str = "",
    ) -> EnvironmentTemplateManifest | None:
        with self._lock:
            self._reload()
            resolved = version or self._active.get(str(template_id or ""), "")
            if not resolved:
                return None
            return self._manifests.get((str(template_id), resolved))

    def list(
        self,
        template_id: str = "",
    ) -> tuple[EnvironmentTemplateManifest, ...]:
        with self._lock:
            self._reload()
            values = [
                manifest
                for (identifier, _version), manifest in self._manifests.items()
                if not template_id or identifier == template_id
            ]
        return tuple(sorted(
            values,
            key=lambda item: (
                item.template_id,
                _version_key(item.version),
                item.created_at,
            ),
        ))

    def publish(
        self,
        template_id: str,
        version: str,
    ) -> EnvironmentTemplateManifest:
        with self._lock, self._file_lock():
            self._reload()
            current = self._require(template_id, version)
            published = current.publish()
            self._manifests[(template_id, version)] = published
            self._active[template_id] = version
            self._save()
            return published

    def deprecate(
        self,
        template_id: str,
        version: str,
    ) -> EnvironmentTemplateManifest:
        with self._lock, self._file_lock():
            self._reload()
            current = self._require(template_id, version)
            deprecated = replace(
                current,
                status=EnvironmentTemplateStatus.DEPRECATED,
            )
            self._manifests[(template_id, version)] = deprecated
            if self._active.get(template_id) == version:
                self._active.pop(template_id, None)
            self._save()
            return deprecated

    def rollback(
        self,
        template_id: str,
        version: str,
    ) -> EnvironmentTemplateManifest:
        with self._lock, self._file_lock():
            self._reload()
            target = self._require(template_id, version)
            if target.status is not EnvironmentTemplateStatus.PUBLISHED:
                raise EnvironmentTemplateRegistryError(
                    "Rollback 目标必须是已发布版本: "
                    f"{target.versioned_id}")
            self._active[template_id] = version
            self._save()
            return target

    def active_version(self, template_id: str) -> str:
        with self._lock:
            self._reload()
            return self._active.get(str(template_id or ""), "")

    def _require(
        self,
        template_id: str,
        version: str,
    ) -> EnvironmentTemplateManifest:
        manifest = self._manifests.get((template_id, version))
        if manifest is None:
            raise EnvironmentTemplateNotFound(
                f"未知 Environment Template: {template_id}@{version}")
        return manifest

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise EnvironmentTemplateRegistryError(
                f"读取 Environment Template Registry 失败: {exc}") from exc
        records = raw.get("templates") if isinstance(raw, Mapping) else None
        if isinstance(records, list):
            for item in records:
                if not isinstance(item, Mapping):
                    continue
                try:
                    manifest = EnvironmentTemplateManifest.from_mapping(item)
                except (TypeError, ValueError):
                    continue
                self._manifests[(manifest.template_id, manifest.version)] = (
                    manifest)
        active = raw.get("active") if isinstance(raw, Mapping) else None
        if isinstance(active, Mapping):
            self._active = {
                str(key): str(value)
                for key, value in active.items()
                if str(value or "").strip()
            }

    def _reload(self) -> None:
        self._manifests = {}
        self._active = {}
        self._load()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {
            "version": 1,
            "active": dict(sorted(self._active.items())),
            "templates": [
                manifest.to_dict()
                for manifest in sorted(
                    self._manifests.values(),
                    key=lambda item: (
                        item.template_id,
                        _version_key(item.version),
                    ),
                )
            ],
        }
        temporary = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.tmp")
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, self.path)
        os.chmod(self.path, 0o600)

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT,
            0o600,
        )
        try:
            try:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass
            yield
        finally:
            try:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            os.close(descriptor)


def _version_key(value: str) -> tuple[object, ...]:
    parts = str(value or "").replace("-", ".").split(".")
    return tuple(
        (1, int(part)) if part.isdigit() else (0, part)
        for part in parts
    )


__all__ = [
    "EnvironmentTemplateNotFound",
    "EnvironmentTemplateRegistryError",
    "LocalEnvironmentTemplateRegistry",
]
