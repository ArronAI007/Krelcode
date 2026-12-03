"""Storage, vector and graph port protocols for state objects."""

from __future__ import annotations

from typing import Mapping, Protocol, Sequence

from krelcode.contracts.state_objects import SemanticRelationType, StorageCapabilities
from krelcode.contracts.state_semantics import ProjectSemanticEntity, ProjectSemanticRelation


class TransactionalStateStoragePort(Protocol):
    @property
    def storage_capabilities(self) -> StorageCapabilities: ...

    def compare_and_set(
        self,
        key: str,
        expected_version: str,
        value: Mapping[str, object],
    ) -> bool: ...


class DistributedObjectStoragePort(Protocol):
    @property
    def storage_capabilities(self) -> StorageCapabilities: ...

    def put_if_absent(
        self,
        key: str,
        value: object,
        *,
        digest: str,
    ) -> bool: ...

    def get(self, key: str) -> object | None: ...

    def delete(self, key: str) -> bool: ...


class VectorIndexPort(Protocol):
    def upsert(
        self,
        object_id: str,
        text: str,
        metadata: Mapping[str, object],
    ) -> None: ...

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        filters: Mapping[str, object] | None = None,
    ) -> tuple[Mapping[str, object], ...]: ...

    def delete(self, object_id: str) -> bool: ...


class GraphStorePort(Protocol):
    def upsert_entity(self, entity: ProjectSemanticEntity) -> None: ...

    def upsert_relation(self, relation: ProjectSemanticRelation) -> None: ...

    def neighbors(
        self,
        entity_id: str,
        *,
        relation_types: Sequence[SemanticRelationType | str] = (),
        depth: int = 1,
    ) -> tuple[ProjectSemanticEntity, ...]: ...

    def impact(
        self,
        entity_id: str,
        *,
        max_depth: int = 3,
    ) -> tuple[ProjectSemanticEntity, ...]: ...


class HybridSearchPort(Protocol):
    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        filters: Mapping[str, object] | None = None,
    ) -> tuple[Mapping[str, object], ...]: ...
