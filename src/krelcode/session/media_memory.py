"""Artifact-backed multimodal memory ingestion and lookup."""

from __future__ import annotations

import base64
import hashlib
import time
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from ..contracts.artifact import (
    ArtifactProvenance,
    ArtifactRef,
    ArtifactStatus,
    ArtifactStorePort,
)
from ..contracts.media_memory import (
    MediaAnalysisRequest,
    MediaAnalysisResult,
    MediaAnalyzerPort,
    MediaEmbeddingIndexPort,
    MediaKeyframe,
    MediaMemoryRecord,
    MediaModality,
    MediaRepresentation,
    MediaRepresentationKind,
    MediaSourceKind,
    MediaTimeRange,
)
from ..contracts.storage_scope import StorageAccessScope
from ..contracts.storage_lifecycle import StorageRetentionClass
from ..contracts.tool import ToolResult
from ..core.messages import ImageBlock, ImageRef, ResourceBlock
from ..storage.artifact_store import ArtifactMetadataConflict
from .media_analyzers import default_media_analyzer
from .memory import MemoryStore
from .memory_models import (
    MAX_ENTRY_CHARS,
    MemoryClass,
    MemoryEntry,
    MemoryKind,
    MemoryOrigin,
    MemoryScope,
    MemoryStabilityLayer,
    MemoryType,
)
from .memory_revalidation import capture_memory_validation_context


class MediaMemoryService:
    """Persist media as immutable artifacts and project searchable text memory."""

    def __init__(
        self,
        artifact_store: ArtifactStorePort,
        memory_store: MemoryStore,
        *,
        workspace_root: Path | None = None,
        analyzer: MediaAnalyzerPort | None = None,
        embedding_index: MediaEmbeddingIndexPort | None = None,
    ) -> None:
        self.artifact_store = artifact_store
        self.memory_store = memory_store
        self.workspace_root = Path(
            workspace_root or memory_store.workspace_root).resolve()
        self.analyzer = analyzer or default_media_analyzer()
        self.embedding_index = embedding_index

    def ingest_image(
        self,
        data: bytes,
        *,
        media_type: str = "image/png",
        name: str = "",
        source_kind: MediaSourceKind | str = MediaSourceKind.USER_UPLOAD,
        related_text: str = "",
        task_id: str = "",
        turn_id: str = "",
        tool_call_id: str = "",
        session_id: str = "",
        project_id: str = "",
        tenant_id: str = "",
        principal_id: str = "",
        file_refs: Iterable[str] = (),
        symbol_refs: Iterable[str] = (),
        metadata: Mapping[str, object] | None = None,
        analysis: MediaAnalysisResult | None = None,
        scope: MemoryScope | str = MemoryScope.SESSION,
    ) -> MediaMemoryRecord:
        return self._ingest(
            MediaModality.IMAGE,
            data,
            media_type=media_type,
            name=name,
            source_kind=source_kind,
            related_text=related_text,
            task_id=task_id,
            turn_id=turn_id,
            tool_call_id=tool_call_id,
            session_id=session_id,
            project_id=project_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            file_refs=file_refs,
            symbol_refs=symbol_refs,
            metadata=metadata,
            analysis=analysis,
            scope=scope,
        )

    def ingest_audio(
        self,
        data: bytes,
        *,
        media_type: str = "audio/mpeg",
        name: str = "",
        source_kind: MediaSourceKind | str = MediaSourceKind.USER_UPLOAD,
        related_text: str = "",
        task_id: str = "",
        turn_id: str = "",
        tool_call_id: str = "",
        session_id: str = "",
        project_id: str = "",
        tenant_id: str = "",
        principal_id: str = "",
        file_refs: Iterable[str] = (),
        symbol_refs: Iterable[str] = (),
        metadata: Mapping[str, object] | None = None,
        analysis: MediaAnalysisResult | None = None,
        scope: MemoryScope | str = MemoryScope.SESSION,
    ) -> MediaMemoryRecord:
        return self._ingest(
            MediaModality.AUDIO,
            data,
            media_type=media_type,
            name=name,
            source_kind=source_kind,
            related_text=related_text,
            task_id=task_id,
            turn_id=turn_id,
            tool_call_id=tool_call_id,
            session_id=session_id,
            project_id=project_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            file_refs=file_refs,
            symbol_refs=symbol_refs,
            metadata=metadata,
            analysis=analysis,
            scope=scope,
        )

    def ingest_video(
        self,
        data: bytes,
        *,
        media_type: str = "video/mp4",
        name: str = "",
        source_kind: MediaSourceKind | str = MediaSourceKind.USER_UPLOAD,
        related_text: str = "",
        task_id: str = "",
        turn_id: str = "",
        tool_call_id: str = "",
        session_id: str = "",
        project_id: str = "",
        tenant_id: str = "",
        principal_id: str = "",
        file_refs: Iterable[str] = (),
        symbol_refs: Iterable[str] = (),
        metadata: Mapping[str, object] | None = None,
        analysis: MediaAnalysisResult | None = None,
        scope: MemoryScope | str = MemoryScope.SESSION,
    ) -> MediaMemoryRecord:
        return self._ingest(
            MediaModality.VIDEO,
            data,
            media_type=media_type,
            name=name,
            source_kind=source_kind,
            related_text=related_text,
            task_id=task_id,
            turn_id=turn_id,
            tool_call_id=tool_call_id,
            session_id=session_id,
            project_id=project_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            file_refs=file_refs,
            symbol_refs=symbol_refs,
            metadata=metadata,
            analysis=analysis,
            scope=scope,
        )

    def ingest_image_refs(
        self,
        images: Sequence[ImageRef],
        *,
        related_text: str = "",
        task_id: str = "",
        turn_id: str = "",
        session_id: str = "",
        project_id: str = "",
        tenant_id: str = "",
        principal_id: str = "",
    ) -> tuple[MediaMemoryRecord, ...]:
        records: list[MediaMemoryRecord] = []
        for index, image in enumerate(images):
            try:
                payload = base64.b64decode(image.data_b64, validate=False)
            except (TypeError, ValueError):
                continue
            name = Path(image.source_path or "").name or f"user-image-{index}"
            records.append(self.ingest_image(
                payload,
                media_type=image.media_type,
                name=name,
                source_kind=MediaSourceKind.USER_UPLOAD,
                related_text=related_text,
                task_id=task_id,
                turn_id=turn_id,
                session_id=session_id,
                project_id=project_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
            ))
        return tuple(records)

    def ingest_tool_result(
        self,
        result: ToolResult,
        *,
        tool_name: str = "",
        task_id: str = "",
        turn_id: str = "",
        tool_call_id: str = "",
        session_id: str = "",
        project_id: str = "",
        tenant_id: str = "",
        principal_id: str = "",
    ) -> tuple[MediaMemoryRecord, ...]:
        source_kind = (
            MediaSourceKind.MCP_TOOL
            if "__" in tool_name
            else MediaSourceKind.TOOL_RESULT
        )
        records: list[MediaMemoryRecord] = []
        for index, block in enumerate(result.blocks):
            data: bytes | None = None
            media_type = ""
            name = f"{tool_name or 'tool'}-media-{index}"
            if isinstance(block, ImageBlock):
                try:
                    data = base64.b64decode(block.data_b64, validate=False)
                except (TypeError, ValueError):
                    data = None
                media_type = block.media_type
                name = block.alt or name
            elif isinstance(block, ResourceBlock) and block.blob:
                try:
                    data = base64.b64decode(block.blob, validate=False)
                except (TypeError, ValueError):
                    data = None
                media_type = str(block.mime_type or "")
                name = block.name or block.uri or name
            if not data or not media_type:
                continue
            modality = _modality_for_media_type(media_type)
            if modality is None:
                continue
            ingest = {
                MediaModality.IMAGE: self.ingest_image,
                MediaModality.AUDIO: self.ingest_audio,
                MediaModality.VIDEO: self.ingest_video,
            }[modality]
            records.append(ingest(
                data,
                media_type=media_type,
                name=name,
                source_kind=source_kind,
                related_text=result.content,
                task_id=task_id,
                turn_id=turn_id,
                tool_call_id=tool_call_id,
                session_id=session_id,
                project_id=project_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
                metadata={
                    "tool_name": tool_name,
                    "source_uri": (
                        block.uri if isinstance(block, ResourceBlock) else ""
                    ),
                },
            ))
        return tuple(records)

    def search(
        self,
        query: str,
        *,
        modality: MediaModality | str | None = None,
        limit: int = 8,
        scopes: Iterable[MemoryScope | str] | None = None,
    ) -> tuple[MediaMemoryRecord, ...]:
        selected_modality = MediaModality(modality) if modality else None
        entries: tuple[MemoryEntry, ...]
        if self.embedding_index is not None and query.strip():
            try:
                ids = tuple(self.embedding_index.search(
                    query,
                    modality=selected_modality,
                    limit=max(1, limit),
                ))
                wanted = set(ids)
                entries = tuple(
                    entry for entry in self.memory_store.list(
                        limit=0, scopes=scopes, include_inactive=False)
                    if entry.id in wanted
                )
            except Exception:
                entries = self.memory_store.search(
                    query,
                    limit=max(1, limit),
                    scopes=scopes,
                )
        else:
            entries = self.memory_store.search(
                query,
                limit=max(1, limit),
                scopes=scopes,
            )
        records: list[MediaMemoryRecord] = []
        for entry in entries:
            record = self.record_for_entry(entry)
            if record is None:
                continue
            if (
                selected_modality is not None
                and record.modality is not selected_modality
            ):
                continue
            records.append(record)
            if len(records) >= limit:
                break
        return tuple(records)

    def record_for_entry(
        self,
        entry: MemoryEntry,
    ) -> MediaMemoryRecord | None:
        metadata = dict(entry.metadata)
        if metadata.get("media_memory") is not True:
            return None
        artifact_id = str(metadata.get("artifact_id") or "")
        if not artifact_id:
            return None
        try:
            artifact = self.artifact_store.stat(
                artifact_id,
                scope=_scope_from_memory_entry(entry),
            )
        except Exception:
            return None
        return _record_from_entry(entry, artifact)

    def _ingest(
        self,
        modality: MediaModality,
        data: bytes,
        *,
        media_type: str,
        name: str,
        source_kind: MediaSourceKind | str,
        related_text: str,
        task_id: str,
        turn_id: str,
        tool_call_id: str,
        session_id: str,
        project_id: str,
        tenant_id: str,
        principal_id: str,
        file_refs: Iterable[str],
        symbol_refs: Iterable[str],
        metadata: Mapping[str, object] | None,
        analysis: MediaAnalysisResult | None,
        scope: MemoryScope | str,
    ) -> MediaMemoryRecord:
        normalized_scope = MemoryScope(scope)
        normalized_source = MediaSourceKind(source_kind)
        payload = bytes(data)
        if not payload:
            raise ValueError("媒体内容不能为空")
        resolved_media_type = str(media_type or "application/octet-stream")
        if _modality_for_media_type(resolved_media_type) is None:
            raise ValueError(
                f"媒体类型 {resolved_media_type!r} 与 {modality.value} 不匹配")
        try:
            artifact = self.artifact_store.put(
                payload,
                media_type=resolved_media_type,
                name=name,
                status=ArtifactStatus.READY,
                source=f"media-memory:{normalized_source.value}",
                session_id=session_id,
                task_id=task_id,
                permission_scope="task",
                tenant_id=tenant_id,
                principal_id=principal_id,
                project_id=project_id,
                retention_class=(
                    StorageRetentionClass.SESSION
                    if normalized_scope is MemoryScope.SESSION
                    else StorageRetentionClass.PROJECT
                ),
                provenance=ArtifactProvenance(
                    source_task_id=task_id,
                    source_workspace_id=str(self.workspace_root),
                    metadata={
                        "turn_id": turn_id,
                        "tool_call_id": tool_call_id,
                        "media_modality": modality.value,
                    },
                ),
                metadata={
                    "media_memory": True,
                    "media_modality": modality.value,
                    "media_source_kind": normalized_source.value,
                    "turn_id": turn_id,
                    "tool_call_id": tool_call_id,
                    "workspace_id": str(self.workspace_root),
                },
            )
        except ArtifactMetadataConflict:
            # Content-addressed artifacts can be reused by later tasks. The
            # artifact keeps its original immutable provenance; the projected
            # memory entry records the current task and turn context.
            digest = hashlib.sha256(payload).hexdigest()
            artifact = self.artifact_store.stat(
                f"sha256:{digest}",
                scope=StorageAccessScope(
                    tenant_id=tenant_id,
                    principal_id=principal_id,
                    project_id=project_id,
                    workspace_id=str(self.workspace_root),
                ),
            )
        if analysis is None:
            analysis = self.analyzer.analyze(MediaAnalysisRequest(
                modality=modality,
                data=payload,
                media_type=resolved_media_type,
                name=name,
                metadata=dict(metadata or {}),
            ))
        representations = list(analysis.representations)
        if related_text.strip() and not any(
            item.kind is MediaRepresentationKind.USER_NOTE
            for item in representations
        ):
            representations.append(MediaRepresentation(
                kind=MediaRepresentationKind.USER_NOTE,
                text=" ".join(related_text.split())[:500],
                confidence=0.6,
            ))
        if not representations:
            representations.append(MediaRepresentation(
                kind=MediaRepresentationKind.FILENAME,
                text=name or "unnamed media",
                confidence=0.2,
            ))
        keyframe_ids: list[str] = []
        for index, keyframe in enumerate(analysis.keyframes):
            keyframe_ids.append(self._store_keyframe(
                keyframe,
                parent_artifact=artifact,
                index=index,
                task_id=task_id,
                session_id=session_id,
                project_id=project_id,
                tenant_id=tenant_id,
                principal_id=principal_id,
            ))
        context = capture_memory_validation_context(
            self.workspace_root,
            text=related_text,
            files=tuple(file_refs),
            symbols=tuple(symbol_refs),
        )
        validated_files = context.get("validated_files")
        validated_symbols = context.get("validated_symbols")
        resolved_files = tuple(
            validated_files.keys()
            if isinstance(validated_files, Mapping) else ()
        )
        resolved_symbols = tuple(
            validated_symbols
            if isinstance(validated_symbols, (list, tuple)) else ()
        )
        memory_metadata: dict[str, object] = {
            **dict(metadata or {}),
            "media_memory": True,
            "modality": modality.value,
            "artifact_id": artifact.artifact_id,
            "artifact_digest": artifact.digest,
            "media_type": artifact.media_type,
            "artifact_name": artifact.name,
            "artifact_size": artifact.size,
            "source_kind": normalized_source.value,
            "source_event_id": f"media:{artifact.artifact_id}",
            "task_id": task_id,
            "turn_id": turn_id,
            "tool_call_id": tool_call_id,
            "session_id": session_id,
            "project_id": project_id,
            "workspace_id": str(self.workspace_root),
            "tenant_id": tenant_id,
            "user_id": principal_id,
            "representations": [
                item.to_dict() for item in representations],
            "analysis_metadata": dict(analysis.metadata),
            "duration_seconds": analysis.duration_seconds,
            "keyframe_artifact_ids": keyframe_ids,
            "file_refs": list(resolved_files),
            "symbol_refs": list(resolved_symbols),
            "git_revision": str(
                context.get("validated_git_revision") or ""),
            "validation": context,
        }
        text = _render_memory_text(
            modality=modality,
            artifact=artifact,
            representations=tuple(representations),
            file_refs=resolved_files,
            symbol_refs=resolved_symbols,
        )
        entry = self.memory_store.add(
            text,
            scope=normalized_scope,
            kind=MemoryKind.NOTE,
            memory_type=MemoryType.REFERENCE,
            origin=(
                MemoryOrigin.USER_EXPLICIT
                if normalized_source is MediaSourceKind.USER_UPLOAD
                else MemoryOrigin.AGENT_INFERRED
            ),
            stability_layer=MemoryStabilityLayer.EVENT_PREFERENCE,
            memory_class=MemoryClass.EPISODIC,
            topic="media-memory",
            source="media-memory",
            source_event_id=f"media:{artifact.artifact_id}",
            confidence=_average_confidence(representations),
            tags=("media", modality.value, normalized_source.value),
            metadata=memory_metadata,
            why="原始媒体作为不可变 Artifact 保留。",
            how_to_apply=(
                "需要核验时通过 artifact_id 重新读取原始媒体，并结合当前代码事实判断。"
            ),
            deduplicate=True,
        )
        record = _record_from_entry(entry, artifact, keyframe_ids=keyframe_ids)
        if self.embedding_index is not None:
            try:
                self.embedding_index.upsert(record)
            except Exception:
                pass
        return record

    def _store_keyframe(
        self,
        keyframe: MediaKeyframe,
        *,
        parent_artifact: ArtifactRef,
        index: int,
        task_id: str,
        session_id: str,
        project_id: str,
        tenant_id: str,
        principal_id: str,
    ) -> str:
        artifact = self.artifact_store.put(
            keyframe.data,
            media_type=keyframe.media_type,
            name=f"{parent_artifact.name or 'video'}-frame-{index}",
            status=ArtifactStatus.READY,
            source="media-memory:video-keyframe",
            task_id=task_id,
            session_id=session_id,
            project_id=project_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            provenance=ArtifactProvenance(
                source_task_id=task_id,
                source_workspace_id=str(self.workspace_root),
                input_refs=(parent_artifact.artifact_id,),
                metadata={
                    "keyframe_timestamp_seconds": keyframe.timestamp_seconds,
                },
            ),
            metadata={
                "media_memory": True,
                "media_modality": "image",
                "derived_kind": "video_keyframe",
                "video_artifact_id": parent_artifact.artifact_id,
                "timestamp_seconds": keyframe.timestamp_seconds,
            },
        )
        return artifact.artifact_id


def _record_from_entry(
    entry: MemoryEntry,
    artifact: ArtifactRef,
    *,
    keyframe_ids: Sequence[str] = (),
) -> MediaMemoryRecord:
    metadata = dict(entry.metadata)
    raw_representations = metadata.get("representations")
    raw_keyframes = metadata.get("keyframe_artifact_ids")
    raw_files = metadata.get("file_refs")
    raw_symbols = metadata.get("symbol_refs")
    representations = tuple(
        MediaRepresentation.from_dict(item)
        for item in (
            raw_representations
            if isinstance(raw_representations, (list, tuple)) else ()
        )
        if isinstance(item, Mapping)
    )
    return MediaMemoryRecord(
        memory_id=entry.id,
        artifact=artifact,
        modality=str(metadata.get("modality") or "image"),
        source_kind=str(metadata.get("source_kind") or "artifact"),
        representations=representations,
        keyframe_artifact_ids=tuple(
            str(item) for item in (
                keyframe_ids
                or (
                    raw_keyframes
                    if isinstance(raw_keyframes, (list, tuple)) else ()
                )
            )
        ),
        task_id=str(metadata.get("task_id") or ""),
        turn_id=str(metadata.get("turn_id") or ""),
        tool_call_id=str(metadata.get("tool_call_id") or ""),
        session_id=str(metadata.get("session_id") or ""),
        project_id=str(metadata.get("project_id") or ""),
        git_revision=str(metadata.get("git_revision") or ""),
        file_refs=tuple(
            str(item) for item in (
                raw_files if isinstance(raw_files, (list, tuple)) else ()
            )),
        symbol_refs=tuple(
            str(item) for item in (
                raw_symbols if isinstance(raw_symbols, (list, tuple)) else ()
            )),
    )


def _render_memory_text(
    *,
    modality: MediaModality,
    artifact: ArtifactRef,
    representations: Sequence[MediaRepresentation],
    file_refs: Sequence[str],
    symbol_refs: Sequence[str],
) -> str:
    lines = [
        f"[Media Memory: {modality.value}]",
        f"artifact: {artifact.artifact_id}",
        f"media_type: {artifact.media_type}",
        f"size: {artifact.size}",
    ]
    if artifact.name:
        lines.append(f"name: {artifact.name}")
    if file_refs:
        lines.append("files: " + ", ".join(file_refs[:8]))
    if symbol_refs:
        lines.append("symbols: " + ", ".join(symbol_refs[:8]))
    for item in representations[:16]:
        label = MediaRepresentationKind(item.kind).value
        if isinstance(item.time_range, MediaTimeRange):
            label += f" {item.time_range.label}"
        lines.append(f"{label}: {item.text}")
    return "\n".join(lines)[:MAX_ENTRY_CHARS - 1]


def _scope_from_memory_entry(entry: MemoryEntry) -> StorageAccessScope:
    asset = entry.asset
    metadata = entry.metadata
    return StorageAccessScope(
        tenant_id=str(asset.tenant_id if asset is not None else ""),
        organization_id=str(
            asset.organization_id if asset is not None else ""),
        principal_id=str(asset.user_id if asset is not None else ""),
        project_id=str(asset.project_id if asset is not None else ""),
        workspace_id=str(metadata.get("workspace_id") or ""),
    )


def _average_confidence(
    representations: Sequence[MediaRepresentation],
) -> float:
    if not representations:
        return 0.5
    return max(0.0, min(
        1.0,
        sum(item.confidence for item in representations)
        / len(representations),
    ))


def _modality_for_media_type(media_type: str) -> MediaModality | None:
    normalized = str(media_type or "").casefold()
    if normalized.startswith("image/"):
        return MediaModality.IMAGE
    if normalized.startswith("audio/"):
        return MediaModality.AUDIO
    if normalized.startswith("video/"):
        return MediaModality.VIDEO
    return None


__all__ = ["MediaMemoryService"]
