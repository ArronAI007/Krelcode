"""Provider-neutral contracts for artifact-backed multimodal memory."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence, cast

from .artifact import ArtifactRef


class MediaModality(str, Enum):
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"


class MediaSourceKind(str, Enum):
    USER_UPLOAD = "user_upload"
    TOOL_RESULT = "tool_result"
    MCP_TOOL = "mcp_tool"
    WORKSPACE = "workspace"
    ARTIFACT = "artifact"


class MediaRepresentationKind(str, Enum):
    OCR = "ocr"
    CAPTION = "caption"
    ALT_TEXT = "alt_text"
    TRANSCRIPT = "transcript"
    FRAME_SUMMARY = "frame_summary"
    FILENAME = "filename"
    USER_NOTE = "user_note"
    METADATA = "metadata"


@dataclass(frozen=True)
class MediaTimeRange:
    start_seconds: float
    end_seconds: float

    def __post_init__(self) -> None:
        start = max(0.0, float(self.start_seconds))
        end = max(start, float(self.end_seconds))
        object.__setattr__(self, "start_seconds", start)
        object.__setattr__(self, "end_seconds", end)

    @property
    def label(self) -> str:
        return f"{_clock(self.start_seconds)}-{_clock(self.end_seconds)}"

    def to_dict(self) -> dict[str, float]:
        return {
            "start_seconds": self.start_seconds,
            "end_seconds": self.end_seconds,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "MediaTimeRange":
        return cls(
            start_seconds=float(str(raw.get("start_seconds") or 0.0)),
            end_seconds=float(str(raw.get("end_seconds") or 0.0)),
        )


@dataclass(frozen=True)
class MediaRepresentation:
    kind: MediaRepresentationKind | str
    text: str
    confidence: float = 0.5
    model_version: str = ""
    language: str = ""
    time_range: MediaTimeRange | Mapping[str, object] | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        text = " ".join(str(self.text or "").split())
        if not text:
            raise ValueError("MediaRepresentation.text 不能为空")
        object.__setattr__(self, "kind", MediaRepresentationKind(self.kind))
        object.__setattr__(self, "text", text)
        object.__setattr__(
            self, "confidence",
            round(max(0.0, min(float(self.confidence), 1.0)), 4))
        object.__setattr__(
            self, "model_version", str(self.model_version or "").strip())
        object.__setattr__(self, "language", str(self.language or "").strip())
        value = self.time_range
        object.__setattr__(
            self,
            "time_range",
            value if isinstance(value, MediaTimeRange)
            else MediaTimeRange.from_dict(value)
            if isinstance(value, Mapping) else None,
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        time_range = (
            self.time_range
            if isinstance(self.time_range, MediaTimeRange) else None
        )
        return {
            "kind": MediaRepresentationKind(self.kind).value,
            "text": self.text,
            "confidence": self.confidence,
            "model_version": self.model_version,
            "language": self.language,
            "start_seconds": (
                time_range.start_seconds if time_range is not None else None
            ),
            "end_seconds": (
                time_range.end_seconds if time_range is not None else None
            ),
            "time_range_label": (
                time_range.label if time_range is not None else ""
            ),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "MediaRepresentation":
        time_range = raw.get("time_range")
        metadata = raw.get("metadata")
        parsed_range: MediaTimeRange | None = None
        if isinstance(time_range, Mapping):
            parsed_range = MediaTimeRange.from_dict(
                cast(Mapping[str, object], time_range))
        elif raw.get("start_seconds") is not None:
            parsed_range = MediaTimeRange(
                start_seconds=float(str(raw.get("start_seconds") or 0.0)),
                end_seconds=float(str(
                    raw.get("end_seconds") or raw.get("start_seconds") or 0.0
                )),
            )
        return cls(
            kind=str(raw.get("kind") or "metadata"),
            text=str(raw.get("text") or ""),
            confidence=float(str(raw.get("confidence") or 0.5)),
            model_version=str(raw.get("model_version") or ""),
            language=str(raw.get("language") or ""),
            time_range=parsed_range,
            metadata=(
                dict(cast(Mapping[str, object], metadata))
                if isinstance(metadata, Mapping) else {}
            ),
        )


@dataclass(frozen=True)
class MediaKeyframe:
    timestamp_seconds: float
    data: bytes
    media_type: str = "image/png"
    description: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "timestamp_seconds",
            max(0.0, float(self.timestamp_seconds)))
        object.__setattr__(self, "data", bytes(self.data))
        object.__setattr__(
            self, "media_type",
            str(self.media_type or "image/png").strip())
        object.__setattr__(
            self, "description", str(self.description or "").strip())


@dataclass(frozen=True)
class MediaAnalysisRequest:
    modality: MediaModality | str
    data: bytes
    media_type: str
    name: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "modality", MediaModality(self.modality))
        object.__setattr__(self, "data", bytes(self.data))
        object.__setattr__(
            self, "media_type",
            str(self.media_type or "application/octet-stream").strip())
        object.__setattr__(self, "name", str(self.name or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class MediaAnalysisResult:
    representations: tuple[MediaRepresentation, ...] = ()
    keyframes: tuple[MediaKeyframe, ...] = ()
    duration_seconds: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "representations", tuple(self.representations))
        object.__setattr__(self, "keyframes", tuple(self.keyframes))
        if self.duration_seconds is not None:
            object.__setattr__(
                self, "duration_seconds",
                max(0.0, float(self.duration_seconds)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class MediaMemoryRecord:
    memory_id: str
    artifact: ArtifactRef
    modality: MediaModality | str
    source_kind: MediaSourceKind | str
    representations: tuple[MediaRepresentation, ...] = ()
    keyframe_artifact_ids: tuple[str, ...] = ()
    task_id: str = ""
    turn_id: str = ""
    tool_call_id: str = ""
    session_id: str = ""
    project_id: str = ""
    git_revision: str = ""
    file_refs: tuple[str, ...] = ()
    symbol_refs: tuple[str, ...] = ()
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "memory_id", "task_id", "turn_id", "tool_call_id",
            "session_id", "project_id", "git_revision",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.memory_id:
            raise ValueError("MediaMemoryRecord.memory_id 不能为空")
        object.__setattr__(self, "modality", MediaModality(self.modality))
        object.__setattr__(
            self, "source_kind", MediaSourceKind(self.source_kind))
        for name in ("keyframe_artifact_ids", "file_refs", "symbol_refs"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip() for item in getattr(self, name)
                    if str(item).strip()
                )),
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "memory_id": self.memory_id,
            "artifact": self.artifact.as_dict(),
            "modality": MediaModality(self.modality).value,
            "source_kind": MediaSourceKind(self.source_kind).value,
            "representations": [
                item.to_dict() for item in self.representations],
            "keyframe_artifact_ids": list(self.keyframe_artifact_ids),
            "task_id": self.task_id,
            "turn_id": self.turn_id,
            "tool_call_id": self.tool_call_id,
            "session_id": self.session_id,
            "project_id": self.project_id,
            "git_revision": self.git_revision,
            "file_refs": list(self.file_refs),
            "symbol_refs": list(self.symbol_refs),
            "created_at": self.created_at,
        }


class MediaAnalyzerPort(Protocol):
    def analyze(self, request: MediaAnalysisRequest) -> MediaAnalysisResult: ...


class MediaEmbeddingIndexPort(Protocol):
    def upsert(self, record: MediaMemoryRecord) -> None: ...

    def search(
        self,
        query: str,
        *,
        modality: MediaModality | str | None = None,
        limit: int = 10,
    ) -> Sequence[str]: ...


def _clock(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


__all__ = [
    "MediaAnalysisRequest",
    "MediaAnalysisResult",
    "MediaAnalyzerPort",
    "MediaEmbeddingIndexPort",
    "MediaKeyframe",
    "MediaMemoryRecord",
    "MediaModality",
    "MediaRepresentation",
    "MediaRepresentationKind",
    "MediaSourceKind",
    "MediaTimeRange",
]
