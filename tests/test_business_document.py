"""Typed business-document baseline, patches and migrations."""

from __future__ import annotations

from pathlib import Path

import pytest

from krelcode.contracts.business_document import (
    BusinessDocument,
    BusinessDocumentMigration,
    BusinessDocumentPatch,
    BusinessDocumentSchema,
)
from krelcode.storage.business_document_store import (
    BusinessDocumentConflict,
    BusinessDocumentPermissionError,
    LocalBusinessDocumentStore,
)


def test_business_document_patch_is_durable_and_checkpoint_referenceable(
    tmp_path: Path,
) -> None:
    path = tmp_path / "documents.json"
    store = LocalBusinessDocumentStore(path)
    store.register_schema(BusinessDocumentSchema(
        kind="repair-plan",
        current_version=1,
        owner="alice",
        write_principals=("coder",),
    ))
    store.create(BusinessDocument(
        document_id="repair-1",
        kind="repair-plan",
        schema_version=1,
        generation=0,
        data={
            "files": [],
            "verification": "pending",
        },
        owner="alice",
        session_id="session-1",
        task_ids=("parent-task",),
    ))

    updated = store.commit(BusinessDocumentPatch(
        document_id="repair-1",
        expected_generation=0,
        schema_version=1,
        set_fields={
            "files": ["src/a.py", "src/b.py"],
            "verification": "tests-running",
        },
        actor_id="coder",
        task_id="parent-task",
    ))
    reference = updated.reference()
    restored = LocalBusinessDocumentStore(path)
    loaded = restored.get("repair-1")

    assert loaded is not None
    assert loaded.generation == 1
    assert loaded.data["verification"] == "tests-running"
    assert reference.generation == 1
    assert reference.digest == loaded.digest

    with pytest.raises(BusinessDocumentConflict):
        store.commit(BusinessDocumentPatch(
            document_id="repair-1",
            expected_generation=0,
            schema_version=1,
            set_fields={"verification": "stale"},
            actor_id="coder",
        ))
    with pytest.raises(BusinessDocumentPermissionError):
        store.commit(BusinessDocumentPatch(
            document_id="repair-1",
            expected_generation=1,
            schema_version=1,
            set_fields={"verification": "forbidden"},
            actor_id="mallory",
        ))

    retry_patch = BusinessDocumentPatch(
        document_id="repair-1",
        expected_generation=1,
        schema_version=1,
        set_fields={"verification": "still-passed"},
        actor_id="coder",
        patch_id="retry-patch",
    )
    first = store.commit(retry_patch)
    replayed = store.commit(retry_patch)
    assert first.generation == 2
    assert replayed.generation == 2
    assert replayed.data["verification"] == "still-passed"


def test_business_document_migrates_baseline_on_load_and_commit(
    tmp_path: Path,
) -> None:
    path = tmp_path / "documents.json"
    v1 = LocalBusinessDocumentStore(path)
    v1.register_schema(BusinessDocumentSchema(
        kind="review",
        current_version=1,
        owner="reviewer",
    ))
    v1.create(BusinessDocument(
        document_id="review-1",
        kind="review",
        schema_version=1,
        generation=0,
        data={"severity": "high", "summary": "race"},
        owner="reviewer",
    ))

    v2 = LocalBusinessDocumentStore(path)
    v2.register_schema(BusinessDocumentSchema(
        kind="review",
        current_version=2,
        owner="reviewer",
    ))
    v2.register_migration(BusinessDocumentMigration(
        kind="review",
        from_version=1,
        to_version=2,
        migrate=lambda data: {
            **dict(data),
            "severity": str(data.get("severity") or "").upper(),
            "status": "open",
        },
    ))
    migrated = v2.get("review-1")

    assert migrated is not None
    assert migrated.schema_version == 2
    assert migrated.data["severity"] == "HIGH"
    assert migrated.data["status"] == "open"

    committed = v2.commit(BusinessDocumentPatch(
        document_id="review-1",
        expected_generation=0,
        schema_version=2,
        set_fields={"status": "resolved"},
        actor_id="reviewer",
    ))
    assert committed.schema_version == 2
    assert committed.data["status"] == "resolved"
