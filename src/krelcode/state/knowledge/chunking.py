"""Structure-aware Markdown and plain-text chunking.

Chunks retain source line ranges, heading ancestry and block types. Fenced code
and table runs remain together whenever they fit the configured budget; an
oversized block is split only at source line boundaries.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Sequence

from krelcode.contracts.knowledge import KnowledgeChunk, KnowledgeDocument, KnowledgeScope
from krelcode.execution.tools.code_entity_anchor import anchors_from_metadata, anchors_to_dicts

MAX_CHUNK_CHARS = 1_400

_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True)
class _Line:
    number: int
    text: str


@dataclass(frozen=True)
class _Section:
    title_path: tuple[str, ...]
    heading_level: int
    lines: tuple[_Line, ...]
    start_line: int
    end_line: int


@dataclass(frozen=True)
class _Block:
    kind: str
    language: str
    lines: tuple[_Line, ...]
    part: int = 1
    parts: int = 1


def chunk_document(
    document: KnowledgeDocument,
    *,
    parser_version: str,
    chunker_version: str,
    embedding_model_version: str,
    max_chars: int = MAX_CHUNK_CHARS,
) -> tuple[KnowledgeChunk, ...]:
    """Build deterministic chunks with source and parent-section anchors."""
    budget = max(200, int(max_chars))
    lines = tuple(
        _Line(number=index, text=text)
        for index, text in enumerate(
            document.content.splitlines() or [document.content],
            start=1,
        )
    )
    anchors = anchors_from_metadata(document.metadata)
    chunks: list[KnowledgeChunk] = []
    ordinal = 0
    for section in _sections(lines, document.title):
        pieces = tuple(_pack_blocks(_blocks(section.lines), budget=budget))
        section_ids: list[str] = []
        for piece in pieces:
            ordinal += 1
            content = _render_piece(piece)
            start_line = piece[0].lines[0].number
            end_line = piece[-1].lines[-1].number
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            chunk_id = (
                f"{document.document_id}#L{start_line}-L{end_line}-{digest[:8]}"
            )
            section_ids.append(chunk_id)
        parent_chunk_id = section_ids[0] if section_ids else ""
        for piece_index, piece in enumerate(pieces):
            ordinal_for_piece = ordinal - len(pieces) + piece_index + 1
            content = _render_piece(piece)
            start_line = piece[0].lines[0].number
            end_line = piece[-1].lines[-1].number
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            chunk_id = section_ids[piece_index]
            block_kinds = tuple(dict.fromkeys(block.kind for block in piece))
            code_languages = tuple(dict.fromkeys(
                block.language
                for block in piece
                if block.kind == "code" and block.language
            ))
            split_blocks = any(block.parts > 1 for block in piece)
            chunks.append(KnowledgeChunk(
                chunk_id=chunk_id,
                document_id=document.document_id,
                content=content,
                ordinal=ordinal_for_piece,
                digest=digest,
                anchors=anchors,
                metadata={
                    "title": document.title,
                    "uri": document.uri,
                    "scope": KnowledgeScope(document.scope).value,
                    "version": document.version.version,
                    "tags": document.tags,
                    "source_digest": document.digest,
                    "parser_version": parser_version,
                    "chunker_version": chunker_version,
                    "embedding_model_version": embedding_model_version,
                    "title_path": list(section.title_path),
                    "parent_context": " > ".join(section.title_path),
                    "heading_level": section.heading_level,
                    "section_start_line": section.start_line,
                    "section_end_line": section.end_line,
                    "line_start": start_line,
                    "line_end": end_line,
                    "block_kinds": list(block_kinds),
                    "code_languages": list(code_languages),
                    "has_table": "table" in block_kinds,
                    "split_block": split_blocks,
                    "parent_chunk_id": (
                        parent_chunk_id
                        if piece_index > 0
                        else ""
                    ),
                    "code_entities": anchors_to_dicts(anchors),
                },
            ))
    return tuple(chunks)


def chunk_search_text(
    chunk: KnowledgeChunk,
    document: KnowledgeDocument,
) -> str:
    """Return text used for lexical and semantic recall without changing evidence."""
    parent_context = str(chunk.metadata.get("parent_context") or "")
    return "\n".join(item for item in (
        document.title,
        parent_context,
        chunk.content,
    ) if item)


def _sections(
    lines: Sequence[_Line],
    document_title: str,
) -> tuple[_Section, ...]:
    sections: list[_Section] = []
    stack: list[tuple[int, str]] = []
    current_path: tuple[str, ...] = (
        (document_title.strip(),) if document_title.strip() else ()
    )
    current_level = 0
    current_start = 0
    in_fence: tuple[str, int] | None = None
    for index, line in enumerate(lines):
        fence = _FENCE_RE.match(line.text)
        if fence is not None:
            marker = fence.group(1)
            if in_fence is None:
                in_fence = (marker[0], len(marker))
            elif marker[0] == in_fence[0] and len(marker) >= in_fence[1]:
                in_fence = None
            continue
        if in_fence is not None:
            continue
        heading = _HEADING_RE.match(line.text)
        if heading is None:
            continue
        if current_start < index:
            section_lines = tuple(lines[current_start:index])
            if _has_content(section_lines):
                sections.append(_Section(
                    title_path=current_path,
                    heading_level=current_level,
                    lines=section_lines,
                    start_line=section_lines[0].number,
                    end_line=section_lines[-1].number,
                ))
        level = len(heading.group(1))
        title = heading.group(2).strip()
        stack = [item for item in stack if item[0] < level]
        stack.append((level, title))
        current_path = tuple(item[1] for item in stack)
        current_level = level
        current_start = index
    if current_start < len(lines):
        section_lines = tuple(lines[current_start:])
        if _has_content(section_lines):
            sections.append(_Section(
                title_path=current_path,
                heading_level=current_level,
                lines=section_lines,
                start_line=section_lines[0].number,
                end_line=section_lines[-1].number,
            ))
    return tuple(sections)


def _has_content(lines: Sequence[_Line]) -> bool:
    return any(line.text.strip() for line in lines)


def _blocks(lines: Sequence[_Line]) -> tuple[_Block, ...]:
    blocks: list[_Block] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.text.strip():
            index += 1
            continue
        fence = _FENCE_RE.match(line.text)
        if fence is not None:
            marker = fence.group(1)
            language = fence.group(2).strip().split(maxsplit=1)[0]
            end = index + 1
            while end < len(lines):
                closing = _FENCE_RE.match(lines[end].text)
                if (
                    closing is not None
                    and closing.group(1)[0] == marker[0]
                    and len(closing.group(1)) >= len(marker)
                ):
                    end += 1
                    break
                end += 1
            blocks.append(_Block(
                kind="code",
                language=language,
                lines=tuple(lines[index:end]),
            ))
            index = end
            continue
        if _is_table_line(line.text):
            end = index + 1
            while end < len(lines) and _is_table_line(lines[end].text):
                end += 1
            blocks.append(_Block(
                kind="table",
                language="",
                lines=tuple(lines[index:end]),
            ))
            index = end
            continue
        end = index + 1
        while (
            end < len(lines)
            and lines[end].text.strip()
            and _FENCE_RE.match(lines[end].text) is None
            and not _is_table_line(lines[end].text)
        ):
            end += 1
        blocks.append(_Block(
            kind="text",
            language="",
            lines=tuple(lines[index:end]),
        ))
        index = end
    return tuple(blocks)


def _is_table_line(text: str) -> bool:
    return text.lstrip().startswith("|")


def _pack_blocks(
    blocks: Sequence[_Block],
    *,
    budget: int,
) -> tuple[tuple[_Block, ...], ...]:
    packed: list[tuple[_Block, ...]] = []
    current: list[_Block] = []
    current_size = 0
    for block in blocks:
        block_size = len(_render_blocks((block,)))
        if block_size > budget:
            if current:
                packed.append(tuple(current))
                current = []
                current_size = 0
            for part in _split_block(block, budget=budget):
                packed.append((part,))
            continue
        separator = 2 if current else 0
        if current and current_size + separator + block_size > budget:
            packed.append(tuple(current))
            current = []
            current_size = 0
            separator = 0
        current.append(block)
        current_size += separator + block_size
    if current:
        packed.append(tuple(current))
    return tuple(packed)


def _split_block(block: _Block, *, budget: int) -> tuple[_Block, ...]:
    pieces: list[tuple[_Line, ...]] = []
    current: list[_Line] = []
    current_size = 0
    for line in block.lines:
        line_size = len(line.text) + 1
        if current and current_size + line_size > budget:
            pieces.append(tuple(current))
            current = []
            current_size = 0
        if line_size > budget:
            if current:
                pieces.append(tuple(current))
                current = []
                current_size = 0
            for offset in range(0, len(line.text), budget):
                text = line.text[offset:offset + budget]
                pieces.append((_Line(number=line.number, text=text),))
            continue
        current.append(line)
        current_size += line_size
    if current:
        pieces.append(tuple(current))
    parts = len(pieces)
    return tuple(
        _Block(
            kind=block.kind,
            language=block.language,
            lines=lines,
            part=index,
            parts=parts,
        )
        for index, lines in enumerate(pieces, start=1)
    )


def _render_piece(blocks: Sequence[_Block]) -> str:
    return _render_blocks(blocks).strip()


def _render_blocks(blocks: Sequence[_Block]) -> str:
    return "\n\n".join(
        "\n".join(line.text for line in block.lines)
        for block in blocks
    )


__all__ = ["MAX_CHUNK_CHARS", "chunk_document", "chunk_search_text"]
