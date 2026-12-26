"""Artifact-backed image, audio and video memory tests."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest

from krelcode.contracts.media_memory import (
    MediaAnalysisResult,
    MediaKeyframe,
    MediaModality,
    MediaRepresentation,
    MediaRepresentationKind,
    MediaSourceKind,
    MediaTimeRange,
)
from krelcode.contracts.tool import ToolResult
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.core.events import EventBus, RunStarted
from krelcode.core.messages import ImageBlock, ResourceBlock
from krelcode.core.messages import ImageRef
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.session.media_memory import MediaMemoryService
from krelcode.state.session.media_memory_tool import MediaMemoryIngestTool
from krelcode.state.session.memory import MemoryStore
from krelcode.state.session.memory_tool import MemorySearchTool
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAusB9Wl2ZD8AAAAASUVORK5CYII=")


def _service(tmp_path: Path, *, index: object | None = None) -> tuple[
    MediaMemoryService, MemoryStore, LocalArtifactStore
]:
    memory = MemoryStore(
        tmp_path,
        user_path=tmp_path / "home" / "entries.jsonl",
        session_id="session-media",
    )
    artifacts = LocalArtifactStore(tmp_path / ".krelcode" / "artifacts")
    service = MediaMemoryService(
        artifacts,
        memory,
        workspace_root=tmp_path,
        embedding_index=index,  # type: ignore[arg-type]
    )
    return service, memory, artifacts


def test_image_memory_keeps_artifact_and_code_context(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    source = tmp_path / "src" / "app.py"
    source.write_text("def main():\n    raise ValueError('bad')\n")
    service, memory, artifacts = _service(tmp_path)

    record = service.ingest_image(
        PNG_1X1,
        name="error.png",
        related_text="Inspect src/app.py and main",
        task_id="task-1",
        turn_id="turn-1",
        session_id="session-media",
        project_id=str(tmp_path),
        metadata={
            "ocr_text": "ValueError: bad",
            "caption": "UI error dialog",
            "alt_text": "error screenshot",
        },
        file_refs=("src/app.py",),
        symbol_refs=("src/app.py::main",),
    )

    assert artifacts.get(record.artifact.artifact_id) == PNG_1X1
    assert record.artifact.media_type == "image/png"
    assert record.source_kind is MediaSourceKind.USER_UPLOAD
    assert any(
        item.kind is MediaRepresentationKind.OCR
        for item in record.representations
    )
    entry = memory.list(limit=0, scopes=("session",))[0]
    assert entry.metadata["media_memory"] is True
    assert entry.metadata["artifact_id"] == record.artifact.artifact_id
    assert entry.metadata["file_refs"] == ["src/app.py"]
    assert "ValueError" in entry.text
    assert entry.text.count("artifact:") == 1
    assert service.search("ValueError", modality="image")


def test_repeated_image_across_tasks_reuses_immutable_artifact(
    tmp_path: Path,
) -> None:
    service, _, _ = _service(tmp_path)
    first = service.ingest_image(
        PNG_1X1,
        name="same-image.png",
        task_id="task-1",
        session_id="session-media",
    )
    second = service.ingest_image(
        PNG_1X1,
        name="same-image.png",
        task_id="task-2",
        session_id="session-media",
    )

    assert second.artifact.artifact_id == first.artifact.artifact_id
    assert second.artifact.provenance.source_task_id == "task-1"


def test_tool_result_images_and_media_resources_are_ingested(
    tmp_path: Path,
) -> None:
    service, memory, _ = _service(tmp_path)
    image = base64.b64encode(PNG_1X1).decode("ascii")
    audio = base64.b64encode(b"audio-bytes").decode("ascii")
    result = ToolResult.from_blocks((
        ImageBlock("image/png", image, alt="MCP screenshot"),
        ResourceBlock(
            uri="mcp://demo/audio",
            name="meeting.mp3",
            mime_type="audio/mpeg",
            blob=audio,
        ),
    ))

    records = service.ingest_tool_result(
        result,
        tool_name="demo__capture",
        task_id="task-1",
        turn_id="turn-1",
        tool_call_id="call-1",
        session_id="session-media",
    )

    assert len(records) == 2
    assert {item.modality for item in records} == {
        MediaModality.IMAGE,
        MediaModality.AUDIO,
    }
    assert any(
        item.source_kind is MediaSourceKind.MCP_TOOL for item in records
    )
    assert any(
        item.metadata.get("media_memory")
        for item in memory.list(limit=0, scopes=("session",))
    )


def test_audio_and_video_keep_timeline_and_keyframes(tmp_path: Path) -> None:
    service, _, artifacts = _service(tmp_path)
    transcript = MediaRepresentation(
        kind=MediaRepresentationKind.TRANSCRIPT,
        text="Click the deploy button",
        time_range=MediaTimeRange(3, 5),
        model_version="asr-test",
    )
    video = service.ingest_video(
        b"fake-video",
        media_type="video/mp4",
        name="repro.mp4",
        analysis=MediaAnalysisResult(
            representations=(transcript,),
            keyframes=(MediaKeyframe(
                timestamp_seconds=4,
                data=PNG_1X1,
                description="deploy button",
            ),),
            duration_seconds=12,
        ),
        task_id="task-1",
        session_id="session-media",
    )
    assert isinstance(video.representations[0].time_range, MediaTimeRange)
    assert video.representations[0].time_range.label == "00:03-00:05"
    assert len(video.keyframe_artifact_ids) == 1
    assert artifacts.get(video.keyframe_artifact_ids[0]) == PNG_1X1

    audio = service.ingest_audio(
        b"fake-audio",
        media_type="audio/mpeg",
        name="memo.mp3",
        analysis=MediaAnalysisResult(
            representations=(
                MediaRepresentation(
                    kind=MediaRepresentationKind.TRANSCRIPT,
                    text="Use the safer migration path",
                    time_range=MediaTimeRange(0, 2),
                ),
            ),
        ),
        task_id="task-1",
        session_id="session-media",
    )
    assert audio.modality is MediaModality.AUDIO
    assert audio.representations[0].time_range is not None


def test_optional_embedding_index_is_only_used_when_injected(
    tmp_path: Path,
) -> None:
    class FakeIndex:
        def __init__(self) -> None:
            self.ids: list[str] = []
            self.upserts: list[object] = []

        def upsert(self, record: object) -> None:
            self.upserts.append(record)
            self.ids.append(getattr(record, "memory_id"))

        def search(
            self,
            query: str,
            *,
            modality: MediaModality | str | None = None,
            limit: int = 10,
        ) -> tuple[str, ...]:
            return tuple(self.ids[:limit])

    index = FakeIndex()
    service, _, _ = _service(tmp_path, index=index)
    record = service.ingest_image(
        PNG_1X1,
        name="design.png",
        metadata={"caption": "architecture diagram"},
    )

    assert index.upserts
    assert service.search("architecture")[0].memory_id == record.memory_id


def test_media_contract_rejects_bad_time_range() -> None:
    with pytest.raises(ValueError):
        MediaRepresentation(kind="transcript", text="")
    assert MediaTimeRange(5, 3).label == "00:05-00:05"


def test_agent_turn_ingests_user_image_before_model_request(
    tmp_path: Path,
) -> None:
    service, memory, _ = _service(tmp_path)
    loop = AgentLoop(
        llm=MockProvider(fallback="ok"),
        registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(),
        media_memory=service,
    )

    asyncio.run(loop.run(
        "请检查这个错误截图 src/app.py",
        images=[ImageRef(
            media_type="image/png",
            data_b64=base64.b64encode(PNG_1X1).decode("ascii"),
            source_path=str(tmp_path / "error.png"),
        )],
    ))

    entries = memory.list(limit=0, scopes=("session",))
    assert entries
    assert entries[0].metadata["media_memory"] is True


def test_image_ingestion_runs_after_unified_turn_start(
    tmp_path: Path,
) -> None:
    events = []
    bus = EventBus()
    bus.subscribe(events.append)

    class MediaProbe:
        run_started = False

        def ingest_image_refs(self, *_args, **_kwargs):
            self.run_started = any(
                isinstance(event, RunStarted) for event in events)
            return ()

    probe = MediaProbe()
    loop = AgentLoop(
        llm=MockProvider(fallback="ok"),
        registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(),
        bus=bus,
        media_memory=probe,  # type: ignore[arg-type]
    )

    asyncio.run(loop.run(
        "图片里是什么？",
        images=[ImageRef(
            media_type="image/png",
            data_b64=base64.b64encode(PNG_1X1).decode("ascii"),
        )],
    ))

    assert probe.run_started is True


def test_memory_search_returns_media_artifact_reference(tmp_path: Path) -> None:
    service, memory, _ = _service(tmp_path)
    record = service.ingest_image(
        PNG_1X1,
        name="failure.png",
        metadata={"ocr_text": "ImportError cannot import name foo"},
        session_id="session-media",
    )
    result = asyncio.run(MemorySearchTool(memory).execute(
        {"query": "ImportError"},
        ToolContext(workspace_root=tmp_path),
    ))

    refs = result.data.get("media_refs")
    assert isinstance(refs, list) and refs
    first = refs[0]
    assert isinstance(first, dict)
    assert first["artifact_id"] == record.artifact.artifact_id
    assert "modality: image" in result.content
    assert "artifact:" in result.content


def test_media_ingest_tool_reads_workspace_file(tmp_path: Path) -> None:
    service, memory, _ = _service(tmp_path)
    media = tmp_path / "artifacts"
    media.mkdir()
    (media / "diagram.png").write_bytes(PNG_1X1)

    result = asyncio.run(MediaMemoryIngestTool(service).execute(
        {
            "path": "artifacts/diagram.png",
            "caption": "service dependency diagram",
            "scope": "session",
        },
        ToolContext(workspace_root=tmp_path),
    ))

    assert result.is_error is False
    assert result.data["modality"] == "image"
    assert memory.list(limit=0, scopes=("session",))
