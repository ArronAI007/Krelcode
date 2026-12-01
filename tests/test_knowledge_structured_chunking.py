"""Structure-aware Knowledge chunking tests."""

from __future__ import annotations

from krelcode.contracts.knowledge import (
    KnowledgeDocument,
    KnowledgeScope,
)
from krelcode.knowledge.chunking import chunk_document, chunk_search_text


def _document(content: str) -> KnowledgeDocument:
    return KnowledgeDocument(
        document_id="doc:test:1",
        source_id="local-project",
        scope=KnowledgeScope.PROJECT,
        title="Service guide",
        uri="file:///service-guide.md",
        content=content,
    )


def test_chunking_preserves_heading_ancestry_code_table_and_lines() -> None:
    document = _document(
        "# Service guide\n\n"
        "Intro.\n\n"
        "## Authentication\n\n"
        "Use the token flow.\n\n"
        "```python\n"
        "# this is code, not a heading\n"
        "def login():\n"
        "    return True\n"
        "```\n\n"
        "| field | meaning |\n"
        "| --- | --- |\n"
        "| token | access token |\n"
    )

    chunks = chunk_document(
        document,
        parser_version="parser-v1",
        chunker_version="chunker-v2",
        embedding_model_version="embed-v1",
    )

    auth = next(
        chunk for chunk in chunks
        if "def login" in chunk.content
    )
    assert auth.metadata["title_path"] == [
        "Service guide",
        "Authentication",
    ]
    assert auth.metadata["parent_context"] == (
        "Service guide > Authentication")
    assert auth.metadata["line_start"] == 5
    assert auth.metadata["line_end"] == 17
    assert "code" in auth.metadata["block_kinds"]
    assert "table" in auth.metadata["block_kinds"]
    assert auth.metadata["code_languages"] == ["python"]
    assert auth.metadata["has_table"] is True
    assert auth.metadata["parser_version"] == "parser-v1"
    assert auth.metadata["chunker_version"] == "chunker-v2"
    assert auth.metadata["embedding_model_version"] == "embed-v1"
    assert "# this is code, not a heading" in auth.content
    assert "Authentication" in chunk_search_text(auth, document)
    assert auth.chunk_id.endswith(f"L5-L17-{auth.digest[:8]}")


def test_oversized_section_links_continuation_to_section_parent() -> None:
    paragraph = "\n".join(
        f"line {index:02d} " + "detail " * 8
        for index in range(1, 40)
    )
    document = _document(
        "# Parent\n\n"
        "## Child\n\n"
        f"{paragraph}\n"
    )

    chunks = chunk_document(
        document,
        parser_version="parser-v1",
        chunker_version="chunker-v2",
        embedding_model_version="embed-v1",
        max_chars=240,
    )
    child_chunks = [
        chunk for chunk in chunks
        if chunk.metadata["parent_context"] == "Parent > Child"
    ]

    assert len(child_chunks) > 1
    parent_id = child_chunks[0].chunk_id
    assert child_chunks[0].metadata["parent_chunk_id"] == ""
    assert all(
        chunk.metadata["parent_chunk_id"] == parent_id
        for chunk in child_chunks[1:]
    )
    assert all(
        chunk.metadata["title_path"] == ["Parent", "Child"]
        for chunk in child_chunks
    )
    assert all(len(chunk.content) <= 240 for chunk in child_chunks)


def test_oversized_code_block_splits_only_at_source_lines() -> None:
    code_lines = "\n".join(
        f"value_{index} = {index}"
        for index in range(30)
    )
    document = _document(
        "# Code\n\n"
        "```python\n"
        f"{code_lines}\n"
        "```\n"
    )

    chunks = chunk_document(
        document,
        parser_version="parser-v1",
        chunker_version="chunker-v2",
        embedding_model_version="embed-v1",
        max_chars=120,
    )
    code_chunks = [
        chunk for chunk in chunks
        if "code" in chunk.metadata["block_kinds"]
    ]

    assert len(code_chunks) > 1
    assert all(chunk.metadata["split_block"] is True for chunk in code_chunks)
    assert all(
        line.startswith("```")
        or line.split(" = ", 1)[0].startswith("value_")
        for chunk in code_chunks
        for line in chunk.content.splitlines()
    )
