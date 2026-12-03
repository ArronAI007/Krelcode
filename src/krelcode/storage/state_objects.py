"""Durable unified state-object catalog and deletion propagation."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Mapping, cast

from krelcode.contracts.state_object_derivation import default_state_consistency_requirements
from krelcode.contracts.state_objects import (
    DeletionMode,
    RebuildCostClass,
    StateAccessPolicy,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
    StorageCapabilities,
)
from krelcode.contracts.state_pointers import StateObjectDeletionPlan
from ..contracts.architecture import ResourceRef
from ..contracts.catalog import (
    CatalogInvalidationReport,
    CatalogInvalidationStatus,
    CatalogLineageAction,
    CatalogQuery,
    PolicyRef,
)
from ..contracts.storage_scope import StorageAccessScope, StorageScopeError
from .catalog_invalidation import LocalCatalogInvalidationStore
from .catalog_lineage import LocalCatalogLineageStore
from .catalog_query import query_catalog


class StateObjectRequirementError(ValueError):
    pass


class LocalStateObjectCatalog:
    def __init__(
        self,
        path: Path,
        *,
        lineage_store: object | None = None,
        invalidation_store: object | None = None,
        require_scope: bool = False,
    ) -> None:
        self.path = Path(path)
        self.lineage_store = lineage_store or LocalCatalogLineageStore(
            self.path.with_name("lineage.jsonl"))
        self.invalidation_store = (
            invalidation_store
            or LocalCatalogInvalidationStore(
                self.path.with_name("invalidations.jsonl"))
        )
        self.require_scope = bool(require_scope)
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
            existing = self._objects.get(manifest.object_id)
            if (
                existing is not None
                and manifest.access_count == 0
                and manifest.last_used_at <= 0
            ):
                manifest = replace(
                    manifest,
                    access_count=existing.access_count,
                    last_used_at=existing.last_used_at,
                    last_verified_at=max(
                        manifest.last_verified_at,
                        existing.last_verified_at,
                    ),
                )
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
            self._append_lineage(
                CatalogLineageAction.UPDATED
                if existing is not None else CatalogLineageAction.CREATED,
                manifest,
            )
            return manifest

    def get(
        self,
        object_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> StateObjectManifest | None:
        if self.require_scope and (
            scope is None
            or not scope.tenant_id
            or not scope.workspace_id
        ):
            raise StorageScopeError(
                "企业 Catalog 精确读取缺少 tenant/workspace 作用域")
        if scope is not None:
            scope.validate()
        with self._lock:
            current = self._objects.get(str(object_id or ""))
        if current is None or scope is None:
            return current
        visible = query_catalog((current,), CatalogQuery(
            object_ids=(current.object_id,),
            tenant_id=scope.tenant_id,
            organization_id=scope.organization_id,
            principal_id=scope.principal_id,
            project_id=scope.project_id,
            workspace_id=scope.workspace_id,
            agent_id=scope.agent_id,
            task_id=scope.task_id,
            execution_id=scope.execution_id,
            limit=1,
        ))
        return visible[0] if visible else None

    def query(self, query: CatalogQuery) -> tuple[StateObjectManifest, ...]:
        with self._lock:
            manifests = tuple(self._objects.values())
        return query_catalog(manifests, query)

    def lifecycle_candidates(
        self,
        *,
        limit: int = 100_000,
    ) -> tuple[StateObjectManifest, ...]:
        """Return manifests for trusted lifecycle planning, without content."""
        with self._lock:
            return tuple(sorted(
                self._objects.values(),
                key=lambda item: item.object_id,
            ))[:max(1, int(limit))]

    def trace(
        self,
        object_id: str,
        *,
        usage_only: bool = False,
    ) -> tuple[object, ...]:
        method = getattr(
            self.lineage_store,
            "usage" if usage_only else "trace",
            None,
        )
        if not callable(method):
            return ()
        return tuple(method(object_id))

    def record_access(
        self,
        object_id: str,
        *,
        principal_id: str = "",
        workspace_id: str = "",
        agent_id: str = "",
        task_id: str = "",
        execution_id: str = "",
        used_by_id: str = "",
        operation: str = "",
        at: float | None = None,
    ) -> StateObjectManifest:
        with self._lock:
            current = self._objects.get(str(object_id or ""))
            if current is None:
                raise KeyError(f"未知 State Object: {object_id}")
            updated = current.record_access(at=at)
            self._objects[updated.object_id] = updated
            self._save()
            consumer_id = str(
                used_by_id or task_id or execution_id or agent_id
            ).strip()
            if consumer_id == updated.object_id:
                consumer_id = ""
            self._append_lineage(
                (
                    CatalogLineageAction.USED_BY
                    if consumer_id else CatalogLineageAction.RETRIEVED
                ),
                updated,
                related_ids=(consumer_id,) if consumer_id else (),
                principal_id=principal_id,
                workspace_id=workspace_id,
                agent_id=agent_id,
                task_id=task_id,
                execution_id=execution_id,
                metadata={
                    "operation": str(operation or "access"),
                    "access_count": updated.access_count,
                },
            )
            return updated

    def used_by(
        self,
        object_id: str,
    ) -> tuple[object, ...]:
        method = getattr(self.lineage_store, "used_by", None)
        return tuple(method(object_id)) if callable(method) else ()

    def derived_from(
        self,
        object_id: str,
    ) -> tuple[object, ...]:
        method = getattr(self.lineage_store, "derived_from", None)
        return tuple(method(object_id)) if callable(method) else ()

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
            self._append_lineage(
                CatalogLineageAction.DERIVED_FROM,
                child,
                related_ids=(parent.object_id,),
            )

    def mark_derived_stale(self, root_object_id: str) -> tuple[str, ...]:
        return self.propagate_staleness(root_object_id).affected_object_ids

    def propagate_staleness(
        self,
        root_object_id: str,
    ) -> CatalogInvalidationReport:
        with self._lock:
            append_report = getattr(
                self.invalidation_store, "append", None)
            if not callable(append_report):
                raise RuntimeError("Catalog invalidation store unavailable")
            started_at = time.time()
            pending = append_report(
                root_object_id=root_object_id,
                status=CatalogInvalidationStatus.PENDING,
                source_system="state-object-catalog",
                started_at=started_at,
            )
            affected = self._descendants(root_object_id)
            observed = time.time()
            invalidated: list[str] = []
            failed: list[str] = []
            missing: list[str] = []
            skip_reasons: dict[str, str] = {}
            for object_id in affected:
                current = self._objects.get(object_id)
                if current is None:
                    missing.append(object_id)
                    skip_reasons[object_id] = "missing-manifest"
                    continue
                try:
                    self._objects[object_id] = replace(
                        current,
                        status=StateObjectStatus.STALE,
                        stale_source=tuple(dict.fromkeys((
                            *current.stale_source,
                            root_object_id,
                        ))),
                        updated_at=observed,
                    )
                except (TypeError, ValueError) as exc:
                    failed.append(object_id)
                    skip_reasons[object_id] = (
                        f"manifest-update-failed:{type(exc).__name__}")
                    continue
                invalidated.append(object_id)
            try:
                if invalidated:
                    self._save()
            except Exception as exc:
                append_report(
                    root_object_id=root_object_id,
                    report_id=pending.report_id,
                    status=CatalogInvalidationStatus.FAILED,
                    source_system="state-object-catalog",
                    started_at=started_at,
                    completed_at=time.time(),
                    affected_object_ids=affected,
                    invalidated_object_ids=tuple(invalidated),
                    failed_object_ids=tuple(failed),
                    missing_object_ids=tuple(missing),
                    skip_reasons=skip_reasons,
                    metadata={"error_type": type(exc).__name__},
                )
                raise
            for object_id in invalidated:
                current = self._objects.get(object_id)
                if current is None:
                    continue
                if not self._append_lineage(
                    CatalogLineageAction.INVALIDATED,
                    current,
                    related_ids=(root_object_id,),
                    metadata={"propagation_report_id": pending.report_id},
                ):
                    failed.append(object_id)
                    skip_reasons[object_id] = "lineage-append-failed"
            status = (
                CatalogInvalidationStatus.INCOMPLETE
                if failed or missing
                else CatalogInvalidationStatus.COMPLETED
            )
            return cast(CatalogInvalidationReport, append_report(
                root_object_id=root_object_id,
                report_id=pending.report_id,
                status=status,
                source_system="state-object-catalog",
                started_at=started_at,
                completed_at=time.time(),
                affected_object_ids=affected,
                invalidated_object_ids=tuple(invalidated),
                failed_object_ids=tuple(failed),
                missing_object_ids=tuple(missing),
                skip_reasons=skip_reasons,
            ))

    def invalidation_report(
        self,
        report_id: str,
    ) -> CatalogInvalidationReport | None:
        method = getattr(self.invalidation_store, "get", None)
        return method(report_id) if callable(method) else None

    def incomplete_invalidations(
        self,
    ) -> tuple[CatalogInvalidationReport, ...]:
        method = getattr(self.invalidation_store, "incomplete", None)
        return tuple(method()) if callable(method) else ()

    def invalidation_reports(
        self,
        *,
        root_object_id: str = "",
        statuses: tuple[CatalogInvalidationStatus | str, ...] = (),
        limit: int = 100,
    ) -> tuple[CatalogInvalidationReport, ...]:
        latest = getattr(self.invalidation_store, "latest", None)
        reports = tuple(latest()) if callable(latest) else ()
        selected_statuses = {
            CatalogInvalidationStatus(item) for item in statuses
        }
        selected = tuple(
            item for item in reports
            if (
                not root_object_id
                or item.root_object_id == str(root_object_id)
            )
            and (
                not selected_statuses
                or item.status in selected_statuses
            )
        )
        return selected[-max(1, int(limit)):]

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
            affected_manifests = {
                item_id: self._objects[item_id]
                for item_id in affected
            }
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
            for item_id in affected:
                if item_id in blocked:
                    continue
                lineage_manifest = affected_manifests.get(item_id)
                if lineage_manifest is not None:
                    self._append_lineage(
                        CatalogLineageAction.DELETED
                        if purge else CatalogLineageAction.REVOKED,
                        lineage_manifest,
                        related_ids=(object_id,),
                        metadata={"deletion_mode": resolved_mode.value},
                    )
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

    def _append_lineage(
        self,
        action: CatalogLineageAction,
        manifest: StateObjectManifest,
        *,
        related_ids: tuple[str, ...] = (),
        principal_id: str = "",
        workspace_id: str = "",
        agent_id: str = "",
        task_id: str = "",
        execution_id: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> bool:
        append = getattr(self.lineage_store, "append", None)
        if not callable(append):
            return False
        try:
            append(
                action,
                subject_id=manifest.object_id,
                related_ids=related_ids,
                tenant_id=manifest.tenant_id,
                project_id=manifest.project_id,
                workspace_id=workspace_id or manifest.workspace_id,
                agent_id=agent_id or manifest.agent_id,
                principal_id=principal_id or manifest.principal_id,
                task_id=task_id or manifest.task_id,
                execution_id=execution_id or manifest.execution_id,
                source=manifest.source,
                source_system=manifest.source_system,
                source_version=manifest.version,
                source_digest=manifest.digest,
                metadata=metadata or {},
            )
            return True
        except Exception:
            return False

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
            workspace_id=str(raw.get("workspace_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            execution_id=str(raw.get("execution_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            owner=str(raw.get("owner") or ""),
            source=str(raw.get("source") or ""),
            source_system=str(raw.get("source_system") or ""),
            version=str(raw.get("version") or ""),
            generation=int(str(raw.get("generation") or 0)),
            digest=str(raw.get("digest") or ""),
            size_bytes=int(str(raw.get("size_bytes") or 0)),
            rebuildable=bool(raw.get("rebuildable", False)),
            rebuild_cost_class=str(
                raw.get("rebuild_cost_class")
                or RebuildCostClass.NONE.value),
            retention_rule_id=str(
                raw.get("retention_rule_id") or ""),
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
            access_policy=_access_policy(raw.get("access_policy")),
            policy_ref=(
                PolicyRef.from_dict(_mapping(raw["policy_ref"]))
                if isinstance(raw.get("policy_ref"), Mapping) else None
            ),
            policy_refs=_policy_refs(raw.get("policy_refs")),
            resource_ref=_resource_ref(raw.get("resource_ref")),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
            expires_at=(
                float(str(raw["expires_at"]))
                if raw.get("expires_at") is not None else None),
            last_used_at=float(str(raw.get("last_used_at") or 0.0)),
            access_count=int(str(raw.get("access_count") or 0)),
            last_verified_at=float(
                str(raw.get("last_verified_at") or 0.0)),
            stale_source=tuple(
                str(item) for item in _sequence(raw.get("stale_source"))),
            metadata=_mapping(raw.get("metadata")),
        )
    except (TypeError, ValueError):
        return None


def _sequence(value: object) -> tuple[object, ...]:
    return tuple(value) if isinstance(value, (list, tuple)) else ()


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _access_policy(value: object) -> StateAccessPolicy:
    raw = value if isinstance(value, Mapping) else {}
    return StateAccessPolicy(
        read_scopes=tuple(
            StateScope(str(item))
            for item in _sequence(raw.get("read_scopes"))),
        write_scopes=tuple(
            StateScope(str(item))
            for item in _sequence(raw.get("write_scopes"))),
        allowed_principal_ids=tuple(
            str(item) for item in _sequence(
                raw.get("allowed_principal_ids"))),
        sensitivity=str(raw.get("sensitivity") or "internal"),
        metadata=_mapping(raw.get("metadata")),
    )


def _policy_refs(value: object) -> tuple[PolicyRef, ...]:
    return tuple(
        PolicyRef.from_dict(item)
        for item in _sequence(value)
        if isinstance(item, Mapping)
    )


def _resource_ref(value: object) -> ResourceRef | None:
    if not isinstance(value, Mapping):
        return None
    return ResourceRef(
        ref_id=str(value.get("ref_id") or ""),
        kind=str(value.get("kind") or "task_state"),
        stable_id=str(value.get("stable_id") or ""),
        version=str(value.get("version") or ""),
        generation=int(str(value.get("generation") or 0)),
        digest=str(value.get("digest") or ""),
        uri=str(value.get("uri") or ""),
        task_id=str(value.get("task_id") or ""),
        tenant_id=str(value.get("tenant_id") or ""),
        owner_principal_id=str(
            value.get("owner_principal_id") or ""),
        storage_backend=str(value.get("storage_backend") or ""),
        content_type=str(value.get("content_type") or ""),
        retention=str(value.get("retention") or ""),
        access_scope=str(value.get("access_scope") or ""),
        created_at=float(str(value.get("created_at") or 0.0)),
        metadata=_mapping(value.get("metadata")),
    )


__all__ = ["LocalStateObjectCatalog", "StateObjectRequirementError"]
