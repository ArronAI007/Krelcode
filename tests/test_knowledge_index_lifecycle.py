"""Knowledge index lifecycle, invalidation and atomic publication tests."""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.contracts.knowledge import KnowledgeIndexStatus
from krelcode.contracts.knowledge_query import KnowledgeQuery
from krelcode.contracts.knowledge_state_objects import (
    knowledge_index_storage_capabilities,
    knowledge_storage_capabilities,
)
from krelcode.contracts.state_objects import StateObjectStatus
from krelcode.state.knowledge.local import LocalKnowledgeBase
from krelcode.state.storage.state_objects import LocalStateObjectCatalog
from krelcode.observability.cost_governance import LocalCostLedger


def _write_doc(root: Path, name: str, text: str) -> None:
    directory = root / ".krelcode" / "knowledge"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    path.with_suffix(path.suffix + ".meta.json").write_text(
        json.dumps({"title": name}),
        encoding="utf-8",
    )


def test_refresh_reuses_unchanged_chunks_and_publishes_versions(
    tmp_path: Path,
) -> None:
    _write_doc(tmp_path, "one.md", "# One\n\nstable knowledge")
    _write_doc(tmp_path, "two.md", "# Two\n\nother knowledge")
    base = LocalKnowledgeBase(
        tmp_path,
        home=tmp_path / "home",
        parser_version="parser-v2",
        chunker_version="chunker-v2",
        embedding_model_version="embed-v2",
    )

    first = base.index_state()
    assert first.generation == 1
    assert first.status is KnowledgeIndexStatus.READY
    assert first.documents == 2
    assert first.added_documents == 2
    assert first.reused_chunks == 0
    assert first.rebuilt_chunks == first.chunks
    assert first.parser_version == "parser-v2"
    assert first.chunker_version == "chunker-v2"
    assert first.embedding_model_version == "embed-v2"
    assert len(first.source_watermark) == 64

    base.refresh()
    second = base.index_state()
    assert second.generation == 2
    assert second.added_documents == 0
    assert second.updated_documents == 0
    assert second.removed_documents == 0
    assert second.reused_chunks == second.chunks
    assert second.rebuilt_chunks == 0
    assert second.source_watermark == first.source_watermark


def test_refresh_invalidates_changed_and_deleted_documents(
    tmp_path: Path,
) -> None:
    catalog = LocalStateObjectCatalog(tmp_path / "state-objects.json")
    catalog.register_capabilities(knowledge_storage_capabilities())
    catalog.register_capabilities(knowledge_index_storage_capabilities())
    _write_doc(tmp_path, "changed.md", "# Changed\n\nold body")
    _write_doc(tmp_path, "deleted.md", "# Deleted\n\nremove me")
    base = LocalKnowledgeBase(
        tmp_path,
        home=tmp_path / "home",
        state_object_catalog=catalog,
    )
    old_documents = {
        document.uri: document for document in base._snapshot.documents
    }
    old_changed = next(
        document for uri, document in old_documents.items()
        if uri.endswith("changed.md")
    )
    old_deleted = next(
        document for uri, document in old_documents.items()
        if uri.endswith("deleted.md")
    )

    _write_doc(tmp_path, "changed.md", "# Changed\n\nnew body")
    (tmp_path / ".krelcode" / "knowledge" / "deleted.md").unlink()
    (
        tmp_path / ".krelcode" / "knowledge" / "deleted.md.meta.json"
    ).unlink()
    _write_doc(tmp_path, "added.md", "# Added\n\nnew document")
    base.refresh()

    state = base.index_state()
    assert state.added_documents == 1
    assert state.updated_documents == 1
    assert state.removed_documents == 1
    changed = catalog.get(old_changed.document_id)
    deleted = catalog.get(old_deleted.document_id)
    assert changed is not None
    assert deleted is not None
    assert changed.status is StateObjectStatus.STALE
    assert deleted.status is StateObjectStatus.STALE
    assert changed.stale_source == (old_changed.document_id,)
    assert deleted.stale_source == (old_deleted.document_id,)


def test_knowledge_retrieval_records_document_and_chunk_usage(
    tmp_path: Path,
) -> None:
    catalog = LocalStateObjectCatalog(tmp_path / "state-objects.json")
    catalog.register_capabilities(knowledge_storage_capabilities())
    catalog.register_capabilities(knowledge_index_storage_capabilities())
    _write_doc(tmp_path, "runbook.md", "# Rollback\n\nrollback safely")
    base = LocalKnowledgeBase(
        tmp_path,
        home=tmp_path / "home",
        state_object_catalog=catalog,
    )

    result = base.search(KnowledgeQuery(
        query="rollback",
        principal="alice",
        workspace_id="workspace-a",
        task_id="task-a",
        execution_id="execution-a",
    ))

    assert result.hits
    hit = result.hits[0]
    document = catalog.get(hit.document.document_id)
    chunk = catalog.get(hit.chunk.chunk_id)
    assert document is not None and document.access_count == 1
    assert chunk is not None and chunk.access_count == 1
    assert catalog.trace(
        hit.chunk.chunk_id, usage_only=True)


def test_knowledge_refresh_records_rebuild_amplification(
    tmp_path: Path,
) -> None:
    ledger = LocalCostLedger(tmp_path / "cost-ledger.jsonl")
    _write_doc(tmp_path, "runbook.md", "# Runbook\n\nrollback safely")
    base = LocalKnowledgeBase(
        tmp_path,
        home=tmp_path / "home",
        cost_ledger=ledger,
    )

    report = ledger.rollup()
    index = report.aggregates[0]
    assert index.index_cost_usd == 0.0
    assert index.rebuild_items > 0
    assert index.rebuild_bytes > 0


def test_source_failure_retains_previous_snapshot_and_degrades_state(
    tmp_path: Path,
) -> None:
    _write_doc(tmp_path, "runbook.md", "# Runbook\n\nrollback safely")
    base = LocalKnowledgeBase(tmp_path, home=tmp_path / "home")
    previous = base._snapshot

    def fail() -> tuple[object, ...]:
        raise RuntimeError("index source unavailable")

    base._sources[0].collect = fail  # type: ignore[method-assign]
    base.refresh()

    current = base._snapshot
    assert current.documents == previous.documents
    assert current.chunks == previous.chunks
    assert current.state.generation == previous.state.generation + 1
    assert current.state.status is KnowledgeIndexStatus.DEGRADED
    assert current.state.source_watermark == previous.state.source_watermark
    assert "RuntimeError" in current.state.issues[0]
