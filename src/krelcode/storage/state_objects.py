"""Durable unified state-object catalog and deletion propagation."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from ..contracts.state_objects import (
    DeletionMode,
    StateObjectDeletionPlan,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
    StorageCapabilities,
    default_state_consistency_requirements,
)


class StateObjectRequirementError(ValueError):
    pass


class LocalStateObjectCatalog:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._objects: dict[str, StateObjectManifest] = {}
        self._capabilities: dict[str, StorageCapabilities] = {}
        self._requirements = dict(default_state_consistency_requirements())
        self._load()

    def register_capabilities(
        self,
        capabilities: StorageCapabilities,
    ) -> StorageCapabilities:
        with self._lock:
            self._capabilities[capabilities.backend] = capabilities
            self._save()
            return capabilities

    def capabilities(self, backend: str = "") -> tuple[StorageCapabilities, ...]:
        with self._lock:
            if backend:
                item = self._capabilities.get(backend)
                return (item,) if item is not None else ()
            return tuple(self._capabilities.values())

    def put(self, manifest: StateObjectManifest) -> StateObjectManifest:
        with self._lock:
            capabilities = self._capabilities.get(manifest.physical_backend)
            if capabilities is None:
                raise StateObjectRequirementError(
                    "State Object backend capability 未注册: "
                    f"{manifest.physical_backend}")
            requirement = self._requirements.get(
                StateObjectKind(manifest.object_kind))
            if requirement is not None:
                errors = requirement.validate(manifest, capabilities)
                if errors:
                    raise StateObjectRequirementError(
                        "State Object 不满足存储能力: "
                        + "; ".join(errors))
            self._objects[manifest.object_id] = manifest
            self._save()
            return manifest

    def get(self, object_id: str) -> StateObjectManifest | None:
        with self._lock:
            return self._objects.get(str(object_id or ""))

    def find(
        self,
        *,
        task_id: str = "",
        kind: StateObjectKind | str | None = None,
        scope: StateScope | str | None = None,
        include_deleted: bool = False,
    ) -> tuple[StateObjectManifest, ...]:
        resolved_kind = StateObjectKind(kind) if kind is not None else None
        resolved_scope = StateScope(scope) if scope is not None else None
        with self._lock:
            return tuple(sorted(
                (
                    item for item in self._objects.values()
                    if (
                        not task_id or item.task_id == str(task_id)
                    )
                    and (
                        resolved_kind is None
                        or item.object_kind is resolved_kind
                    )
                    and (
                        resolved_scope is None
                        or item.scope is resolved_scope
                    )
                    and (
                        include_deleted
                        or item.status is not StateObjectStatus.DELETED
                    )
                ),
                key=lambda item: item.updated_at,
            ))

    def add_derivation(
        self,
        parent_object_id: str,
        child_object_id: str,
    ) -> None:
        with self._lock:
            parent = self._objects.get(parent_object_id)
            child = self._objects.get(child_object_id)
            if parent is None or child is None:
                raise KeyError("派生对象的 parent/child 不存在")
            self._objects[parent.object_id] = replace(
                parent,
                derived_objects=tuple(dict.fromkeys((
                    *parent.derived_objects,
                    child.object_id,
                ))),
            )
            self._objects[child.object_id] = replace(
                child,
                derived_from=tuple(dict.fromkeys((
                    *child.derived_from,
                    parent.object_id,
                ))),
            )
            self._save()

    def mark_derived_stale(self, root_object_id: str) -> tuple[str, ...]:
        with self._lock:
            affected = self._descendants(root_object_id)
            for object_id in affected:
                current = self._objects.get(object_id)
                if current is not None:
                    self._objects[object_id] = replace(
                        current,
                        status=StateObjectStatus.STALE,
                    )
            if affected:
                self._save()
            return affected

    def delete(
        self,
        object_id: str,
        *,
        mode: DeletionMode | str,
        reason: str = "",
        policy_version: str = "",
    ) -> StateObjectDeletionPlan:
        resolved_mode = DeletionMode(mode)
        with self._lock:
            root = self._objects.get(object_id)
            if root is None:
                raise KeyError(f"未知 State Object: {object_id}")
            affected = self._descendants(object_id)
            derived_indexes = tuple(
                item for item in affected
                if item in self._objects
                and self._objects[item].object_kind in {
                    StateObjectKind.KNOWLEDGE_CHUNK,
                    StateObjectKind.CONTEXT_SUMMARY,
                    StateObjectKind.REPO_MAP_CACHE,
                    StateObjectKind.SEMANTIC_RELATION,
                }
            )
            blocked = tuple(
                item for item in affected
                if (
                    self._objects[item].status is StateObjectStatus.LEGAL_HOLD
                    or resolved_mode is DeletionMode.LEGAL_HOLD
                )
            )
            purge = resolved_mode is DeletionMode.PURGE
            for item_id in affected:
                if item_id in blocked:
                    continue
                current = self._objects[item_id]
                if purge:
                    self._objects.pop(item_id, None)
                else:
                    self._objects[item_id] = replace(
                        current,
                        status=(
                            StateObjectStatus.LEGAL_HOLD
                            if resolved_mode is DeletionMode.LEGAL_HOLD
                            else StateObjectStatus.STALE
                            if resolved_mode is DeletionMode.DECAY
                            else StateObjectStatus.ARCHIVED
                            if resolved_mode is DeletionMode.ARCHIVE
                            else StateObjectStatus.SUPERSEDED
                            if resolved_mode is DeletionMode.SUPERSEDE
                            else StateObjectStatus.READ_BLOCKED
                            if resolved_mode is DeletionMode.BLOCK_READS
                            else StateObjectStatus.QUARANTINED
                            if resolved_mode is DeletionMode.QUARANTINE
                            else StateObjectStatus.DELETED
                        ),
                    )
            self._save()
            return StateObjectDeletionPlan(
                root_object_id=object_id,
                mode=resolved_mode,
                affected_object_ids=affected,
                blocked_object_ids=blocked,
                purge_object_ids=affected if purge else (),
                derived_indexes=derived_indexes,
                reason=reason,
                policy_version=policy_version,
                metadata={"root": root.to_dict()},
            )

    def _descendants(self, root_object_id: str) -> tuple[str, ...]:
        output: list[str] = []
        seen: set[str] = set()

        def visit(object_id: str) -> None:
            if object_id in seen:
                return
            seen.add(object_id)
            output.append(object_id)
            current = self._objects.get(object_id)
            if current is None:
                return
            for child in current.derived_objects:
                visit(child)

        visit(root_object_id)
        return tuple(output)

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError):
            return
        objects = raw.get("objects") if isinstance(raw, Mapping) else None
        if isinstance(objects, list):
            for item in objects:
                if isinstance(item, Mapping):
                    manifest = _manifest(item)
                    if manifest is not None:
                        self._objects[manifest.object_id] = manifest
        capabilities = (
            raw.get("capabilities") if isinstance(raw, Mapping) else None)
        if isinstance(capabilities, list):
            for item in capabilities:
                if not isinstance(item, Mapping):
                    continue
                try:
                    capability = StorageCapabilities(
                        backend=str(item.get("backend") or ""),
                        transactional=bool(item.get("transactional", False)),
                        append_only=bool(item.get("append_only", False)),
                        object_versioning=bool(
                            item.get("object_versioning", False)),
                        full_text_search=bool(
                            item.get("full_text_search", False)),
                        vector_search=bool(item.get("vector_search", False)),
                        graph_relations=bool(
                            item.get("graph_relations", False)),
                        snapshot=bool(item.get("snapshot", False)),
                        atomic_delete=bool(item.get("atomic_delete", False)),
                        consistency_model=str(
                            item.get("consistency_model") or "eventual"),
                        metadata=dict(item.get("metadata") or {}),
                    )
                except (TypeError, ValueError):
                    continue
                self._capabilities[capability.backend] = capability

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps({
            "version": 1,
            "objects": [
                item.to_dict()
                for item in sorted(
                    self._objects.values(),
                    key=lambda value: value.updated_at,
                )
            ],
            "capabilities": [
                item.to_dict()
                for item in sorted(
                    self._capabilities.values(),
                    key=lambda value: value.backend,
                )
            ],
        }, ensure_ascii=False, sort_keys=True, default=str) + "\n",
            encoding="utf-8")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


def _manifest(raw: Mapping[str, object]) -> StateObjectManifest | None:
    try:
        return StateObjectManifest(
            object_id=str(raw.get("object_id") or ""),
            object_kind=str(raw.get("object_kind") or "task_state"),
            scope=str(raw.get("scope") or "task"),
            tenant_id=str(raw.get("tenant_id") or ""),
            principal_id=str(raw.get("principal_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            owner=str(raw.get("owner") or ""),
            source=str(raw.get("source") or ""),
            version=str(raw.get("version") or ""),
            generation=int(str(raw.get("generation") or 0)),
            digest=str(raw.get("digest") or ""),
            status=str(raw.get("status") or "active"),
            sensitivity=str(raw.get("sensitivity") or "internal"),
            retention=str(raw.get("retention") or ""),
            consistency_class=str(
                raw.get("consistency_class") or "object_versioned"),
            physical_backend=str(raw.get("physical_backend") or ""),
            derived_from=tuple(
                str(item) for item in _sequence(raw.get("derived_from"))),
            derived_objects=tuple(
                str(item) for item in _sequence(raw.get("derived_objects"))),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
            expires_at=(
                float(str(raw["expires_at"]))
                if raw.get("expires_at") is not None else None),
            metadata=_mapping(raw.get("metadata")),
        )
    except (TypeError, ValueError):
        return None


def _sequence(value: object) -> tuple[object, ...]:
    return tuple(value) if isinstance(value, (list, tuple)) else ()


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = ["LocalStateObjectCatalog", "StateObjectRequirementError"]
