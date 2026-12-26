"""Read-write tool for ingesting workspace media into multimodal memory."""

from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any, Dict

from krelcode.contracts.tool import ToolContext, ToolResult, ToolTier
from krelcode.contracts.media_memory import MediaModality
from krelcode.core.tool_prompt import ToolPromptExample
from .media_memory import MediaMemoryService
from .memory_models import MemoryScope


class MediaMemoryIngestTool:
    name = "media_memory_ingest"
    tool_tier = ToolTier.DISCOVERABLE
    description = (
        "Store an image, audio, or video file as an immutable Artifact and create "
        "a linked text memory. Optional OCR/caption/transcript text is used as "
        "the searchable representation."
    )
    when_to_use = (
        "A screenshot, diagram, recording, or voice note is relevant to the task.",
        "The original media should remain retrievable for later verification.",
    )
    when_not_to_use = (
        "The file is sensitive and should not be retained.",
        "Only temporary visual inspection is needed.",
    )
    prompt_examples = (
        ToolPromptExample(
            title="Ingest a failure screenshot",
            input={
                "path": "artifacts/failure.png",
                "caption": "The checkout page shows a 500 error.",
                "ocr_text": "HTTP 500",
            },
            description="Keep the screenshot and make its OCR text searchable.",
        ),
    )
    prompt_version = "1"
    parameters: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "media_type": {"type": "string"},
            "name": {"type": "string"},
            "caption": {"type": "string"},
            "ocr_text": {"type": "string"},
            "transcript": {"type": "string"},
            "transcript_segments": {"type": "array"},
            "frame_summaries": {"type": "array"},
            "file_refs": {"type": "array", "items": {"type": "string"}},
            "symbol_refs": {"type": "array", "items": {"type": "string"}},
            "scope": {
                "type": "string",
                "enum": ["user", "project", "session"],
                "default": "session",
            },
        },
        "required": ["path"],
    }
    read_only = False
    internal = False

    def __init__(self, service: MediaMemoryService) -> None:
        self.service = service

    async def execute(
        self,
        args: Dict[str, Any],
        ctx: ToolContext,
    ) -> ToolResult:
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            return ToolResult(content="path 不能为空", is_error=True)
        path = (ctx.workspace_root / raw_path).resolve(strict=False)
        root = ctx.workspace_root.resolve()
        if root not in path.parents or not path.is_file():
            return ToolResult(
                content="媒体文件不存在或越出工作区", is_error=True)
        try:
            data = path.read_bytes()
        except OSError as exc:
            return ToolResult(content=f"读取媒体失败: {exc}", is_error=True)
        media_type = str(args.get("media_type") or "").strip()
        if not media_type:
            media_type = mimetypes.guess_type(path.name)[0] or ""
        modality = media_type.split("/", 1)[0].lower()
        if modality not in {"image", "audio", "video"}:
            return ToolResult(
                content=f"不是受支持的图片、音频或视频: {media_type or 'unknown'}",
                is_error=True,
            )
        metadata: dict[str, object] = {
            key: args[key]
            for key in (
                "caption", "ocr_text", "transcript",
                "transcript_segments", "frame_summaries",
            )
            if key in args
        }
        scope = MemoryScope(str(args.get("scope") or "session"))
        ingest = {
            "image": self.service.ingest_image,
            "audio": self.service.ingest_audio,
            "video": self.service.ingest_video,
        }[modality]
        try:
            runtime = getattr(ctx, "runtime", None)
            record = ingest(
                data,
                media_type=media_type,
                name=str(args.get("name") or path.name),
                related_text=str(args.get("caption") or ""),
                task_id=str(getattr(ctx, "task_id", "") or ""),
                session_id=str(
                    getattr(runtime, "session_id", "") or ""),
                project_id=str(ctx.workspace_root),
                file_refs=_strings(args.get("file_refs")),
                symbol_refs=_strings(args.get("symbol_refs")),
                metadata=metadata,
                scope=scope,
            )
        except Exception as exc:
            return ToolResult(
                content=f"媒体记忆写入失败: {exc}", is_error=True)
        return ToolResult(
            content=(
                f"已写入媒体记忆 {record.memory_id}\n"
                f"artifact: {record.artifact.artifact_id}\n"
                f"modality: {MediaModality(record.modality).value}"
            ),
            data={
                "memory_id": record.memory_id,
                "artifact_id": record.artifact.artifact_id,
                "modality": MediaModality(record.modality).value,
                "media_type": record.artifact.media_type,
                "keyframe_artifact_ids": list(record.keyframe_artifact_ids),
            },
        )


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value if str(item).strip())


__all__ = ["MediaMemoryIngestTool"]
