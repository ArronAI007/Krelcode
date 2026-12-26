"""Knowledge and Memory anchors to stable code-graph entities."""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.contracts.knowledge_query import KnowledgeQuery
from krelcode.core.evidence import evidence_record_from_memory
from krelcode.state.knowledge import LocalKnowledgeBase
from krelcode.state.session.memory import MemoryStore
from krelcode.execution.tools.code_graph import code_entity_id


def test_knowledge_chunk_carries_declared_code_entity_anchors(
    tmp_path: Path,
) -> None:
    directory = tmp_path / ".krelcode" / "knowledge"
    directory.mkdir(parents=True)
    document = directory / "auth.md"
    document.write_text(
        "# Authentication\n\nUse the login helper.",
        encoding="utf-8",
    )
    document.with_suffix(".md.meta.json").write_text(
        json.dumps({
            "title": "Authentication",
            "code_entities": [
                "module:src/auth.py",
                "symbol:src/auth.py#login",
                {
                    "entity_type": "test",
                    "source": "tests/test_auth.py",
                    "qualified_name": "test_login",
                    "confidence": 0.9,
                },
            ],
        }),
        encoding="utf-8",
    )
    base = LocalKnowledgeBase(tmp_path, home=tmp_path / "home")

    result = base.search(KnowledgeQuery(query="login"))

    assert result.hits
    anchors = result.hits[0].chunk.anchors
    assert {item.entity_id for item in anchors} == {
        code_entity_id("module", "src/auth.py"),
        code_entity_id("symbol", "src/auth.py", "login"),
        code_entity_id("symbol", "tests/test_auth.py", "test_login"),
    }
    evidence_anchors = result.hits[0].to_evidence().metadata["code_entities"]
    assert isinstance(evidence_anchors, list)
    assert len(evidence_anchors) == 3


def test_memory_anchors_survive_persistence_and_enter_evidence(
    tmp_path: Path,
) -> None:
    store = MemoryStore(tmp_path, user_path=tmp_path / "memory.jsonl")
    entry = store.add(
        "Authentication changes must preserve login compatibility.",
        scope="project",
        memory_type="project",
        why="compatibility contract",
        how_to_apply="check API callers",
        metadata={
            "code_entities": [
                "symbol:src/auth.py#login",
                {"entity_type": "module", "source": "src/auth.py"},
            ],
        },
    )

    assert {
        item.entity_id for item in entry.code_entities
    } == {
        code_entity_id("module", "src/auth.py"),
        code_entity_id("symbol", "src/auth.py", "login"),
    }
    reloaded = MemoryStore(tmp_path, user_path=tmp_path / "memory.jsonl")
    loaded = next(
        item for item in reloaded.list() if item.id == entry.id)
    assert loaded.code_entities == entry.code_entities
    evidence = evidence_record_from_memory(loaded)
    assert evidence.metadata["code_entities"] == [
        item.to_dict() for item in loaded.code_entities
    ]
