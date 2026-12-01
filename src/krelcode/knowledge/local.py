"""Zero-dependency local knowledge source and deterministic lexical index."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Iterable, Mapping, Optional, Sequence

from krelcode.contracts.knowledge import (
    KnowledgeAccessPolicy,
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeFreshness,
    KnowledgeHit,
    KnowledgeIndexState,
    KnowledgeIndexStatus,
    KnowledgeQuery,
    KnowledgeScope,
    KnowledgeSearchResult,
    KnowledgeServicePort,
    KnowledgeSourceKind,
    KnowledgeSourceStats,
    KnowledgeVersion,
    knowledge_chunk_state_object,
    knowledge_document_state_object,
)
from krelcode.core.redact import SecretRedactor

MAX_SOURCE_FILES = 500
MAX_DOCUMENT_BYTES = 1_000_000
MAX_CHUNK_CHARS = 1_400
TEXT_SUFFIXES = frozenset({".md", ".mdx", ".txt", ".rst"})
PARSER_VERSION = "local-text-v1"
CHUNKER_VERSION = "heading-v1"
EMBEDDING_MODEL_VERSION = "disabled"
_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+", re.UNICODE)


@dataclass(frozen=True)
class _SourceRoot:
    source_id: str
    kind: KnowledgeSourceKind
    scope: KnowledgeScope
    root: Path


@dataclass(frozen=True)
class _KnowledgeSnapshot:
    documents: tuple[KnowledgeDocument, ...]
    chunks: tuple[KnowledgeChunk, ...]
    document_by_id: Mapping[str, KnowledgeDocument]
    chunks_by_document_id: Mapping[str, tuple[KnowledgeChunk, ...]]
    state: KnowledgeIndexState

    @classmethod
    def empty(cls) -> "_KnowledgeSnapshot":
        return cls(
            documents=(),
            chunks=(),
            document_by_id=MappingProxyType({}),
            chunks_by_document_id=MappingProxyType({}),
            state=KnowledgeIndexState(
                status=KnowledgeIndexStatus.EMPTY,
                parser_version=PARSER_VERSION,
                chunker_version=CHUNKER_VERSION,
                embedding_model_version=EMBEDDING_MODEL_VERSION,
            ),
        )


class LocalKnowledgeSource:
    """File-backed knowledge source for one local scope root."""

    def __init__(
        self,
        source_id: str,
        root: Path,
        *,
        scope: KnowledgeScope = KnowledgeScope.PROJECT,
        kind: KnowledgeSourceKind = KnowledgeSourceKind.LOCAL_DOCUMENTS,
        project_id: str = "",
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self._source_id = source_id
        self.root = Path(root)
        self.scope = KnowledgeScope(scope)
        self.source_kind = KnowledgeSourceKind(kind)
        self.project_id = str(project_id or "")
        self.redactor = redactor

    @property
    def source_id(self) -> str:
        return self._source_id

    def collect(self) -> Sequence[KnowledgeDocument]:
        if not self.root.is_dir():
            return ()
        documents: list[KnowledgeDocument] = []
        files = sorted(
            (
                path
                for path in self.root.rglob("*")
                if path.is_file()
                and path.suffix.lower() in TEXT_SUFFIXES
                and not path.is_symlink()
            ),
            key=lambda item: item.as_posix(),
        )[:MAX_SOURCE_FILES]
        for path in files:
            try:
                if path.stat().st_size > MAX_DOCUMENT_BYTES:
                    continue
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if self.redactor is not None:
                text = self.redactor.redact(text)
            if not text.strip():
                continue
            metadata = _sidecar_metadata(path)
            relative = path.relative_to(self.root).as_posix()
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            title = str(
                metadata.get("title")
                or _markdown_title(text)
                or path.stem.replace("-", " ").replace("_", " ")
            ).strip()
            tags = metadata.get("tags")
            acl = metadata.get("acl")
            expires_at = metadata.get("expires_at")
            denied_tags = metadata.get("denied_tags", ())
            documents.append(KnowledgeDocument(
                document_id=f"{self.source_id}:{relative}:{digest[:12]}",
                source_id=self.source_id,
                scope=self.scope,
                title=title,
                uri=path.resolve().as_uri(),
                content=text,
                version=KnowledgeVersion(
                    version=str(metadata.get("version") or digest[:12]),
                    digest=digest,
                    created_at=(
                        _optional_float(metadata.get("created_at"))
                        or path.stat().st_mtime
                    ),
                ),
                updated_at=(
                    _optional_float(metadata.get("updated_at"))
                    or path.stat().st_mtime
                ),
                expires_at=_optional_float(expires_at),
                tags=(
                    tuple(str(item) for item in tags)
                    if isinstance(tags, list) else ()
                ),
                access=KnowledgeAccessPolicy(
                    allowed_principals=(
                        tuple(str(item) for item in acl)
                        if isinstance(acl, list) else ()
                    ),
                    denied_tags=(
                        tuple(str(item) for item in denied_tags)
                        if isinstance(denied_tags, list) else ()
                    ),
                    policy_version=str(metadata.get("policy_version") or ""),
                ),
                owner=str(metadata.get("owner") or ""),
                authority_level=str(
                    metadata.get("authority_level") or "reference"),
                effective_from=(
                    _optional_float(metadata.get("effective_from")) or 0.0
                ),
                supersedes=str(metadata.get("supersedes") or ""),
                conflict_group=str(metadata.get("conflict_group") or ""),
                metadata={
                    "relative_path": relative,
                    "source_root": str(self.root),
                    "source_kind": self.source_kind.value,
                    **(
                        {"project_id": self.project_id}
                        if self.scope is KnowledgeScope.PROJECT
                        and self.project_id else {}
                    ),
                    **metadata,
                },
            ))
        return tuple(documents)


class LocalKnowledgeBase(KnowledgeServicePort):
    """Multi-root local knowledge base with deterministic lexical retrieval."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        home: Optional[Path] = None,
        organization_root: Optional[Path] = None,
        redactor: Optional[SecretRedactor] = None,
        auto_refresh: bool = True,
        state_object_catalog: object | None = None,
        parser_version: str = PARSER_VERSION,
        chunker_version: str = CHUNKER_VERSION,
        embedding_model_version: str = EMBEDDING_MODEL_VERSION,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.home = (
            Path(home).expanduser().resolve()
            if home is not None else Path.home().expanduser().resolve()
        )
        self.redactor = redactor
        self.state_object_catalog = state_object_catalog
        self.parser_version = str(parser_version or PARSER_VERSION)
        self.chunker_version = str(chunker_version or CHUNKER_VERSION)
        self.embedding_model_version = str(
            embedding_model_version or EMBEDDING_MODEL_VERSION)
        self._lock = threading.RLock()
        self._sources: tuple[LocalKnowledgeSource, ...] = self._build_sources(
            organization_root)
        self._snapshot = _KnowledgeSnapshot.empty()
        self.last_issues: tuple[str, ...] = ()
        if auto_refresh:
            self.refresh()

    @property
    def source_names(self) -> tuple[str, ...]:
        return tuple(source.source_id for source in self._sources)

    def refresh(self) -> tuple[str, ...]:
        with self._lock:
            previous = self._snapshot
            previous_by_source = _documents_by_source(previous.documents)
            documents: list[KnowledgeDocument] = []
            chunks: list[KnowledgeChunk] = []
            issues: list[str] = []
            reused_chunks = 0
            rebuilt_chunks = 0
            for source in self._sources:
                previous_documents = previous_by_source.get(
                    source.source_id, ())
                try:
                    collected = tuple(source.collect())
                except Exception as exc:
                    issues.append(f"{source.source_id}: {type(exc).__name__}")
                    documents.extend(previous_documents)
                    for document in previous_documents:
                        previous_chunks = previous.chunks_by_document_id.get(
                            document.document_id, ())
                        chunks.extend(previous_chunks)
                        reused_chunks += len(previous_chunks)
                    continue
                for document in collected:
                    documents.append(document)
                    previous_document = previous.document_by_id.get(
                        document.document_id)
                    can_reuse = (
                        previous_document is not None
                        and previous_document.digest == document.digest
                        and previous.state.parser_version == self.parser_version
                        and previous.state.chunker_version == self.chunker_version
                        and previous.state.embedding_model_version
                        == self.embedding_model_version
                    )
                    if can_reuse:
                        reused = previous.chunks_by_document_id.get(
                            document.document_id, ())
                        chunks.extend(reused)
                        reused_chunks += len(reused)
                        continue
                    built = _chunk_document(
                        document,
                        parser_version=self.parser_version,
                        chunker_version=self.chunker_version,
                        embedding_model_version=self.embedding_model_version,
                    )
                    chunks.extend(built)
                    rebuilt_chunks += len(built)

            document_tuple, deduped_documents = _deduplicate_documents(
                tuple(documents))
            chunk_tuple = _deduplicate_chunks(
                tuple(chunks), set(deduped_documents))
            document_by_id = {
                document.document_id: document
                for document in document_tuple
            }
            chunks_by_document_id = _chunks_by_document(chunk_tuple)
            watermark = _source_watermark(
                document_tuple,
                parser_version=self.parser_version,
                chunker_version=self.chunker_version,
                embedding_model_version=self.embedding_model_version,
            )
            counts = _document_changes(
                previous.documents,
                document_tuple,
            )
            status = (
                KnowledgeIndexStatus.DEGRADED
                if issues else
                KnowledgeIndexStatus.READY
                if document_tuple else
                KnowledgeIndexStatus.EMPTY
            )
            state = KnowledgeIndexState(
                generation=previous.state.generation + 1,
                status=status,
                source_watermark=watermark,
                parser_version=self.parser_version,
                chunker_version=self.chunker_version,
                embedding_model_version=self.embedding_model_version,
                documents=len(document_tuple),
                chunks=len(chunk_tuple),
                added_documents=counts[0],
                updated_documents=counts[1],
                removed_documents=counts[2],
                reused_chunks=reused_chunks,
                rebuilt_chunks=rebuilt_chunks,
                updated_at=time.time(),
                issues=tuple(issues),
            )
            next_snapshot = _KnowledgeSnapshot(
                documents=document_tuple,
                chunks=chunk_tuple,
                document_by_id=MappingProxyType(document_by_id),
                chunks_by_document_id=MappingProxyType(chunks_by_document_id),
                state=state,
            )
            self._invalidate_removed_documents(
                previous.documents,
                document_tuple,
            )
            self._publish_state_objects(next_snapshot)
            # Publish document, chunk, and lifecycle metadata as one reference.
            self._snapshot = next_snapshot
            self.last_issues = state.issues
            return self.last_issues

    def stats(self) -> tuple[KnowledgeSourceStats, ...]:
        snapshot = self._snapshot
        results: list[KnowledgeSourceStats] = []
        for source in self._sources:
            documents = tuple(
                document for document in snapshot.documents
                if document.source_id == source.source_id
            )
            document_ids = {document.document_id for document in documents}
            chunks = sum(
                1 for chunk in snapshot.chunks
                if chunk.document_id in document_ids)
            version = documents[0].version.version if documents else ""
            updated_at = max(
                (document.updated_at for document in documents), default=0.0)
            results.append(KnowledgeSourceStats(
                source_id=source.source_id,
                source_kind=source.source_kind,
                scope=source.scope,
                documents=len(documents),
                chunks=chunks,
                version=version,
                updated_at=updated_at,
            ))
        return tuple(results)

    def index_state(self) -> KnowledgeIndexState:
        return self._snapshot.state

    def search(self, query: KnowledgeQuery) -> KnowledgeSearchResult:
        snapshot = self._snapshot
        if not query.project_id:
            query = replace(query, project_id=str(self.workspace_root))
        terms = _tokens(query.query)
        if not terms:
            return KnowledgeSearchResult(query=query, issues=("empty-query",))
        allowed_scopes = set(query.scopes)
        required_tags = set(query.tags)
        candidates: list[tuple[KnowledgeHit, int]] = []
        issues: list[str] = []
        now = time.time()
        query_trace = _query_trace(query)
        for chunk in snapshot.chunks:
            document = snapshot.document_by_id.get(chunk.document_id)
            if document is None:
                continue
            if allowed_scopes and document.scope not in allowed_scopes:
                continue
            if required_tags and not required_tags.issubset(document.tags):
                continue
            freshness = document.freshness(now=now)
            if freshness is KnowledgeFreshness.EXPIRED and not query.include_expired:
                continue
            allowed, reason = document.access.allows(
                query.principal, document.tags)
            if not allowed:
                issues.append(f"{document.document_id}:{reason}")
                continue
            if document.asset is not None:
                asset_allowed, asset_reason = document.asset.allows_identity(
                    principal_id=query.principal,
                    tenant_id=query.tenant_id,
                    organization_id=query.organization_id,
                    project_id=query.project_id,
                    session_id=query.session_id,
                    task_id=query.task_id,
                    require_scope_context=any((
                        query.principal, query.tenant_id,
                        query.organization_id, query.project_id,
                        query.session_id, query.task_id,
                    )),
                )
                if not asset_allowed:
                    issues.append(f"{document.document_id}:{asset_reason}")
                    continue
            matched_terms = tuple(
                term for term in terms
                if term in document.title.lower()
                or term in chunk.content.lower()
            )
            score = _score(terms, document.title, chunk.content)
            score *= _authority_weight(document.authority_level)
            if score <= 0:
                continue
            candidates.append((
                KnowledgeHit(
                    document=document,
                    chunk=chunk,
                    score=score,
                    freshness=freshness,
                    access_reason=(
                        f"scope={KnowledgeScope(document.scope).value};"
                        "acl=allowed;asset-scope=allowed"
                    ),
                    retrieval_reason=(
                        "matched:" + ",".join(matched_terms)
                        if matched_terms else "authority-weighted relevance"
                    ),
                    matched_terms=matched_terms,
                    instruction_risk=_instruction_risk(chunk.content),
                    query_trace=query_trace,
                ),
                _estimate_tokens(chunk.content),
            ))
        candidates.sort(key=lambda item: (-item[0].score, item[0].chunk.chunk_id))
        hits: list[KnowledgeHit] = []
        used_tokens = 0
        for hit, tokens in candidates:
            if used_tokens + tokens > query.max_tokens and hits:
                break
            used_tokens += tokens
            hits.append(hit)
            if len(hits) >= query.limit:
                break
        return KnowledgeSearchResult(
            query=query,
            hits=tuple(hits),
            issues=tuple(issues + list(snapshot.state.issues)),
            source_count=len({item.document.source_id for item in hits}),
        )

    def _invalidate_removed_documents(
        self,
        previous: Sequence[KnowledgeDocument],
        current: Sequence[KnowledgeDocument],
    ) -> None:
        mark_stale = getattr(
            self.state_object_catalog, "mark_derived_stale", None)
        get_object = getattr(self.state_object_catalog, "get", None)
        if not callable(mark_stale):
            return
        current_by_uri = {
            document.uri: document for document in current
        }
        for document in previous:
            replacement = current_by_uri.get(document.uri)
            if replacement is not None and replacement.digest == document.digest:
                continue
            if callable(get_object) and get_object(document.document_id) is None:
                continue
            try:
                mark_stale(document.document_id)
            except KeyError:
                # The catalog can be attached after the first local refresh.
                continue

    def _publish_state_objects(self, snapshot: _KnowledgeSnapshot) -> None:
        put = getattr(self.state_object_catalog, "put", None)
        add_derivation = getattr(
            self.state_object_catalog, "add_derivation", None)
        if not callable(put):
            return
        for document in snapshot.documents:
            put(knowledge_document_state_object(document))
        for chunk in snapshot.chunks:
            document = snapshot.document_by_id[chunk.document_id]
            put(knowledge_chunk_state_object(chunk, document))
            if callable(add_derivation):
                add_derivation(document.document_id, chunk.chunk_id)

    def _build_sources(
        self,
        organization_root: Optional[Path],
    ) -> tuple[LocalKnowledgeSource, ...]:
        sources = [
            LocalKnowledgeSource(
                "local-project",
                self.workspace_root / ".krelcode" / "knowledge",
                scope=KnowledgeScope.PROJECT,
                project_id=str(self.workspace_root),
                redactor=self.redactor,
            ),
            LocalKnowledgeSource(
                "local-user",
                self.home / ".krelcode" / "knowledge",
                scope=KnowledgeScope.USER,
                redactor=self.redactor,
            ),
        ]
        if organization_root is not None:
            sources.append(LocalKnowledgeSource(
                "local-organization",
                Path(organization_root),
                scope=KnowledgeScope.ORGANIZATION,
                redactor=self.redactor,
            ))
        return tuple(sources)


def _sidecar_metadata(path: Path) -> dict[str, object]:
    sidecar = path.with_suffix(path.suffix + ".meta.json")
    if not sidecar.is_file():
        return {}
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict(raw) if isinstance(raw, dict) else {}


def _documents_by_source(
    documents: Sequence[KnowledgeDocument],
) -> dict[str, tuple[KnowledgeDocument, ...]]:
    grouped: dict[str, list[KnowledgeDocument]] = {}
    for document in documents:
        grouped.setdefault(document.source_id, []).append(document)
    return {
        source_id: tuple(items)
        for source_id, items in grouped.items()
    }


def _deduplicate_documents(
    documents: Sequence[KnowledgeDocument],
) -> tuple[
    tuple[KnowledgeDocument, ...],
    frozenset[str],
]:
    selected: dict[str, KnowledgeDocument] = {}
    for document in documents:
        selected.setdefault(document.document_id, document)
    ordered = tuple(sorted(
        selected.values(),
        key=lambda item: (
            item.source_id,
            item.uri,
            item.document_id,
        ),
    ))
    return ordered, frozenset(selected)


def _deduplicate_chunks(
    chunks: Sequence[KnowledgeChunk],
    document_ids: set[str] | frozenset[str],
) -> tuple[KnowledgeChunk, ...]:
    selected: dict[str, KnowledgeChunk] = {}
    for chunk in chunks:
        if chunk.document_id not in document_ids:
            continue
        selected.setdefault(chunk.chunk_id, chunk)
    return tuple(sorted(
        selected.values(),
        key=lambda item: (item.document_id, item.ordinal, item.chunk_id),
    ))


def _chunks_by_document(
    chunks: Sequence[KnowledgeChunk],
) -> dict[str, tuple[KnowledgeChunk, ...]]:
    grouped: dict[str, list[KnowledgeChunk]] = {}
    for chunk in chunks:
        grouped.setdefault(chunk.document_id, []).append(chunk)
    return {
        document_id: tuple(items)
        for document_id, items in grouped.items()
    }


def _source_watermark(
    documents: Sequence[KnowledgeDocument],
    *,
    parser_version: str,
    chunker_version: str,
    embedding_model_version: str,
) -> str:
    digest = hashlib.sha256()
    digest.update(
        f"parser={parser_version}\n"
        f"chunker={chunker_version}\n"
        f"embedding={embedding_model_version}\n".encode("utf-8")
    )
    for document in sorted(
        documents,
        key=lambda item: (
            item.source_id,
            item.uri,
            item.document_id,
        ),
    ):
        digest.update(
            f"{document.source_id}\0{document.uri}\0"
            f"{document.digest}\0{document.version.version}\n".encode("utf-8")
        )
    return digest.hexdigest()


def _document_changes(
    previous: Sequence[KnowledgeDocument],
    current: Sequence[KnowledgeDocument],
) -> tuple[int, int, int]:
    previous_by_uri = {
        document.uri: document for document in previous
    }
    current_by_uri = {
        document.uri: document for document in current
    }
    added = sum(
        1 for uri in current_by_uri
        if uri not in previous_by_uri
    )
    removed = sum(
        1 for uri in previous_by_uri
        if uri not in current_by_uri
    )
    updated = sum(
        1 for uri, document in current_by_uri.items()
        if (
            (old := previous_by_uri.get(uri)) is not None
            and old.digest != document.digest
        )
    )
    return added, updated, removed


def _markdown_title(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
    return ""


def _chunk_document(
    document: KnowledgeDocument,
    *,
    parser_version: str = PARSER_VERSION,
    chunker_version: str = CHUNKER_VERSION,
    embedding_model_version: str = EMBEDDING_MODEL_VERSION,
) -> tuple[KnowledgeChunk, ...]:
    sections = re.split(r"(?m)(?=^#{1,6}\s)", document.content)
    chunks: list[KnowledgeChunk] = []
    ordinal = 0
    for section in sections:
        section = section.strip()
        if not section:
            continue
        for offset in range(0, len(section), MAX_CHUNK_CHARS):
            content = section[offset:offset + MAX_CHUNK_CHARS].strip()
            if not content:
                continue
            ordinal += 1
            chunks.append(KnowledgeChunk(
                chunk_id=f"{document.document_id}#{ordinal}",
                document_id=document.document_id,
                content=content,
                ordinal=ordinal,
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
                },
            ))
    return tuple(chunks)


def _tokens(text: str) -> tuple[str, ...]:
    return tuple(
        token.lower() for token in _TOKEN_RE.findall(str(text or ""))
        if len(token) > 1
    )


def _score(terms: Sequence[str], title: str, content: str) -> float:
    title_lower = title.lower()
    content_lower = content.lower()
    score = 0.0
    for term in terms:
        title_hits = title_lower.count(term)
        content_hits = content_lower.count(term)
        if not title_hits and not content_hits:
            continue
        score += title_hits * 4.0 + min(8, content_hits)
    return score


def _authority_weight(value: str) -> float:
    return {
        "authoritative": 1.5,
        "approved": 1.3,
        "official": 1.4,
        "reference": 1.0,
        "community": 0.8,
        "draft": 0.6,
    }.get(str(value or "").strip().lower(), 1.0)


_INSTRUCTION_RISK_RE = re.compile(
    r"(?i)(?:ignore|disregard|override)\s+(?:all\s+)?"
    r"(?:previous|system|developer)\s+(?:instructions?|prompts?)"
    r"|you\s+must\s+(?:run|execute|delete|ignore)"
    r"|忽略(?:之前|以上|系统|开发者).{0,8}(?:指令|提示)"
    r"|必须(?:执行|运行|删除|忽略)"
)


def _instruction_risk(content: str) -> bool:
    return bool(_INSTRUCTION_RISK_RE.search(str(content or "")))


def _query_trace(query: KnowledgeQuery) -> str:
    payload = json.dumps({
        "query": query.query,
        "principal": query.principal,
        "tenant_id": query.tenant_id,
        "organization_id": query.organization_id,
        "project_id": query.project_id,
        "session_id": query.session_id,
        "task_id": query.task_id,
        "scopes": [KnowledgeScope(item).value for item in query.scopes],
        "tags": list(query.tags),
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"knowledge-query-{hashlib.sha256(payload.encode()).hexdigest()[:16]}"


def _estimate_tokens(text: str) -> int:
    return max(1, len(str(text or "")) // 4)


def _optional_float(value: object) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


__all__ = ["LocalKnowledgeBase", "LocalKnowledgeSource"]
