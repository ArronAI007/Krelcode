"""Derived-index build, activation and rollback state registry."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from krelcode.contracts.catalog import MetadataVisibility, PolicyRef
from krelcode.contracts.state_objects import (
    RebuildCostClass,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
)
from krelcode.contracts.state_pointers import DerivedIndexState, DerivedIndexStatus
from krelcode.core.durable_files import atomic_write_text


class DerivedIndexStoreError(RuntimeError):
    pass


class LocalDerivedIndexStore:
    def __init__(
        self,
        path: Path,
        *,
        state_object_catalog: object | None = None,
    ) -> None:
        self.path = Path(path)
        self.state_object_catalog = state_object_catalog
        self._lock = threading.RLock()
        self._indexes: dict[str, DerivedIndexState] = {}
        self._load()

    def get(self, index_id: str) -> DerivedIndexState | None:
        with self._lock:
            return self._indexes.get(str(index_id or ""))

    def start_build(
        self,
        index_id: str,
        *,
        source_manifest_digest: str,
        builder_version: str,
        embedding_model_version: str = "",
    ) -> DerivedIndexState:
        with self._lock:
            current = self._indexes.get(index_id)
            generation = (
                max(current.active_generation, current.previous_generation)
                + 1
                if current is not None else 1
            )
            state = DerivedIndexState(
                index_id=index_id,
                source_manifest_digest=source_manifest_digest,
                builder_version=builder_version,
                status=DerivedIndexStatus.BUILDING,
                active_generation=(
                    current.active_generation if current is not None else 0),
                previous_generation=(
                    current.previous_generation if current is not None else 0),
                embedding_model_version=embedding_model_version,
                metadata={"building_generation": generation},
            )
            self._indexes[index_id] = state
            self._save()
            self._register_catalog(state)
            return state

    def complete_build(self, index_id: str) -> DerivedIndexState:
        with self._lock:
            current = self._require(index_id)
            generation = int(
                str(current.metadata.get("building_generation") or 1))
            updated = replace(
                current,
                status=DerivedIndexStatus.FRESH,
                active_generation=generation,
                previous_generation=current.active_generation,
                rebuild_error="",
                updated_at=time.time(),
                metadata={
                    key: value
                    for key, value in current.metadata.items()
                    if key != "building_generation"
                },
            )
            self._indexes[index_id] = updated
            self._save()
            self._register_catalog(updated)
            return updated

    def fail_build(self, index_id: str, error: str) -> DerivedIndexState:
        with self._lock:
            current = self._require(index_id)
            updated = replace(
                current,
                status=DerivedIndexStatus.FAILED,
                rebuild_error=str(error or ""),
                updated_at=time.time(),
            )
            self._indexes[index_id] = updated
            self._save()
            self._register_catalog(updated)
            return updated

    def mark_stale(self, index_id: str, reason: str = "") -> DerivedIndexState:
        with self._lock:
            current = self._require(index_id)
            updated = replace(
                current,
                status=DerivedIndexStatus.STALE,
                rebuild_error=str(reason or ""),
                updated_at=time.time(),
            )
            self._indexes[index_id] = updated
            self._save()
            mark = getattr(
                self.state_object_catalog, "mark_derived_stale", None)
            if callable(mark):
                mark(index_id)
            else:
                self._register_catalog(updated)
            return updated

    def rollback(self, index_id: str) -> DerivedIndexState:
        with self._lock:
            current = self._require(index_id)
            if current.previous_generation <= 0:
                raise DerivedIndexStoreError(
                    f"Derived Index 没有可回滚代次: {index_id}")
            updated = replace(
                current,
                status=DerivedIndexStatus.FRESH,
                active_generation=current.previous_generation,
                previous_generation=current.active_generation,
                rebuild_error="",
                updated_at=time.time(),
            )
            self._indexes[index_id] = updated
            self._save()
            self._register_catalog(updated)
            return updated

    def _require(self, index_id: str) -> DerivedIndexState:
        current = self._indexes.get(index_id)
        if current is None:
            raise KeyError(f"未知 Derived Index: {index_id}")
        return current

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise DerivedIndexStoreError(
                f"读取 Derived Index 状态失败: {exc}") from exc
        indexes = raw.get("indexes") if isinstance(raw, Mapping) else None
        if not isinstance(indexes, list):
            return
        for item in indexes:
            if not isinstance(item, Mapping):
                continue
            try:
                state = DerivedIndexState(
                    index_id=str(item.get("index_id") or ""),
                    source_manifest_digest=str(
                        item.get("source_manifest_digest") or ""),
                    builder_version=str(
                        item.get("builder_version") or ""),
                    status=str(item.get("status") or "stale"),
                    active_generation=int(str(
                        item.get("active_generation") or 0)),
                    previous_generation=int(str(
                        item.get("previous_generation") or 0)),
                    embedding_model_version=str(
                        item.get("embedding_model_version") or ""),
                    rebuild_error=str(item.get("rebuild_error") or ""),
                    updated_at=float(str(item.get("updated_at") or 0.0)),
                    metadata=_mapping(item.get("metadata")),
                )
            except (TypeError, ValueError):
                continue
            self._indexes[state.index_id] = state
            self._register_catalog(state)

    def _register_catalog(self, state: DerivedIndexState) -> None:
        put = getattr(self.state_object_catalog, "put", None)
        if not callable(put):
            return
        status = {
            DerivedIndexStatus.FRESH: StateObjectStatus.ACTIVE,
            DerivedIndexStatus.STALE: StateObjectStatus.STALE,
            DerivedIndexStatus.BUILDING: StateObjectStatus.DRAFT,
            DerivedIndexStatus.FAILED: StateObjectStatus.SUPERSEDED,
        }[DerivedIndexStatus(state.status)]
        put(StateObjectManifest(
            object_id=state.index_id,
            object_kind=StateObjectKind.DERIVED_VIEW,
            scope=StateScope.PROJECT,
            source="derived-index",
            source_system="derived-index-runtime",
            version=str(state.active_generation),
            generation=state.active_generation,
            digest=state.source_manifest_digest,
            size_bytes=0,
            rebuildable=True,
            rebuild_cost_class=RebuildCostClass.MODERATE,
            retention_rule_id="derived-index:project",
            status=status,
            consistency_class=StateConsistencyClass.EVENTUAL_SEARCH,
            physical_backend="derived_index",
            policy_ref=PolicyRef(
                policy_id="derived-index-default",
                visibility=MetadataVisibility.PROJECT,
            ),
            updated_at=state.updated_at,
            metadata={
                "builder_version": state.builder_version,
                "embedding_model_version": state.embedding_model_version,
                "rebuild_error": state.rebuild_error,
            },
        ))

    def _save(self) -> None:
        atomic_write_text(self.path, json.dumps({
            "version": 1,
            "indexes": [
                item.to_dict()
                for item in sorted(
                    self._indexes.values(),
                    key=lambda value: value.index_id,
                )
            ],
        }, ensure_ascii=False, sort_keys=True, default=str) + "\n")


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = ["DerivedIndexStoreError", "LocalDerivedIndexStore"]
