"""Deterministic media analyzers and extension points for OCR/ASR adapters."""

from __future__ import annotations

import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Mapping, Sequence

from ..contracts.media_memory import (
    MediaAnalysisRequest,
    MediaAnalysisResult,
    MediaAnalyzerPort,
    MediaKeyframe,
    MediaModality,
    MediaRepresentation,
    MediaRepresentationKind,
    MediaTimeRange,
)


class LocalMetadataMediaAnalyzer:
    """Build searchable representations from media metadata and sidecar text.

    OCR, ASR and generative captioning are intentionally ports, not hidden
    network calls. Callers may provide their outputs in ``metadata`` or inject
    a different analyzer without changing the memory/artifact boundary.
    """

    _TEXT_FIELDS = {
        "ocr_text": MediaRepresentationKind.OCR,
        "caption": MediaRepresentationKind.CAPTION,
        "alt_text": MediaRepresentationKind.ALT_TEXT,
        "transcript": MediaRepresentationKind.TRANSCRIPT,
        "user_note": MediaRepresentationKind.USER_NOTE,
        "frame_summary": MediaRepresentationKind.FRAME_SUMMARY,
    }

    def analyze(self, request: MediaAnalysisRequest) -> MediaAnalysisResult:
        metadata = dict(request.metadata)
        representations: list[MediaRepresentation] = []
        for key, kind in self._TEXT_FIELDS.items():
            text = " ".join(str(metadata.get(key) or "").split())
            if text:
                representations.append(MediaRepresentation(
                    kind=kind,
                    text=text,
                    confidence=float(str(metadata.get("confidence") or 0.5)),
                    model_version=str(metadata.get("model_version") or ""),
                    language=str(metadata.get("language") or ""),
                ))
        representations.extend(_segment_representations(
            metadata.get("transcript_segments"),
            kind=MediaRepresentationKind.TRANSCRIPT,
        ))
        representations.extend(_segment_representations(
            metadata.get("frame_summaries"),
            kind=MediaRepresentationKind.FRAME_SUMMARY,
        ))
        if request.name:
            representations.append(MediaRepresentation(
                kind=MediaRepresentationKind.FILENAME,
                text=request.name,
                confidence=1.0,
            ))
        if request.modality is MediaModality.IMAGE:
            dimensions = image_dimensions(request.data)
            if dimensions is not None:
                width, height = dimensions
                representations.append(MediaRepresentation(
                    kind=MediaRepresentationKind.METADATA,
                    text=f"image dimensions: {width}x{height}",
                    confidence=1.0,
                ))
        duration = metadata.get("duration_seconds")
        try:
            parsed_duration = (
                max(0.0, float(str(duration)))
                if duration is not None else None
            )
        except (TypeError, ValueError):
            parsed_duration = None
        return MediaAnalysisResult(
            representations=tuple(representations),
            duration_seconds=parsed_duration,
            metadata={"analyzer": "local_metadata", **metadata},
        )


class TesseractOcrAnalyzer:
    """Optional local OCR adapter; never downloads or calls a remote model."""

    def __init__(self, executable: str = "tesseract", *, timeout: float = 15.0):
        self.executable = str(executable or "tesseract")
        self.timeout = max(1.0, float(timeout))

    @property
    def available(self) -> bool:
        try:
            return subprocess.run(
                [self.executable, "--version"],
                capture_output=True,
                timeout=2.0,
                check=False,
            ).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def analyze(self, request: MediaAnalysisRequest) -> MediaAnalysisResult:
        if request.modality is not MediaModality.IMAGE:
            return MediaAnalysisResult(metadata={"analyzer": "tesseract"})
        if not self.available:
            return MediaAnalysisResult(metadata={"analyzer": "tesseract"})
        suffix = Path(request.name).suffix or ".img"
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix) as handle:
                handle.write(request.data)
                handle.flush()
                completed = subprocess.run(
                    [self.executable, handle.name, "stdout"],
                    capture_output=True,
                    text=True,
                    timeout=self.timeout,
                    check=False,
                )
        except (OSError, subprocess.TimeoutExpired):
            return MediaAnalysisResult(metadata={"analyzer": "tesseract"})
        text = " ".join(completed.stdout.split()) if completed.returncode == 0 else ""
        if not text:
            return MediaAnalysisResult(metadata={"analyzer": "tesseract"})
        return MediaAnalysisResult(
            representations=(
                MediaRepresentation(
                    kind=MediaRepresentationKind.OCR,
                    text=text,
                    confidence=0.6,
                    model_version="tesseract",
                ),
            ),
            metadata={"analyzer": "tesseract"},
        )


class CompositeMediaAnalyzer:
    def __init__(self, analyzers: Sequence[object]) -> None:
        self.analyzers = tuple(analyzers)

    def analyze(self, request: MediaAnalysisRequest) -> MediaAnalysisResult:
        representations: list[MediaRepresentation] = []
        keyframes: list[MediaKeyframe] = []
        metadata: dict[str, object] = {}
        duration: float | None = None
        for analyzer in self.analyzers:
            analyze = getattr(analyzer, "analyze", None)
            if not callable(analyze):
                continue
            try:
                result = analyze(request)
            except Exception:
                continue
            if not isinstance(result, MediaAnalysisResult):
                continue
            representations.extend(result.representations)
            keyframes.extend(result.keyframes)
            metadata.update(dict(result.metadata))
            if result.duration_seconds is not None:
                duration = result.duration_seconds
        return MediaAnalysisResult(
            representations=tuple(representations),
            keyframes=tuple(keyframes),
            duration_seconds=duration,
            metadata=metadata,
        )


def default_media_analyzer() -> MediaAnalyzerPort:
    local = LocalMetadataMediaAnalyzer()
    ocr = TesseractOcrAnalyzer()
    if not ocr.available:
        return local
    return CompositeMediaAnalyzer((ocr, local))


def _segment_representations(
    raw: object,
    *,
    kind: MediaRepresentationKind,
) -> tuple[MediaRepresentation, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    output: list[MediaRepresentation] = []
    for item in raw[:64]:
        if not isinstance(item, Mapping):
            continue
        text = " ".join(str(item.get("text") or "").split())
        if not text:
            continue
        try:
            start = float(str(item.get("start_seconds") or 0.0))
            end = float(str(item.get("end_seconds") or start))
        except (TypeError, ValueError):
            start, end = 0.0, 0.0
        output.append(MediaRepresentation(
            kind=kind,
            text=text,
            confidence=float(str(item.get("confidence") or 0.5)),
            model_version=str(item.get("model_version") or ""),
            language=str(item.get("language") or ""),
            time_range=MediaTimeRange(start, end) if end > start else None,
        ))
    return tuple(output)


def image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Read dimensions for common image formats without third-party packages."""
    payload = bytes(data)
    try:
        if payload.startswith(b"\x89PNG\r\n\x1a\n") and len(payload) >= 24:
            return struct.unpack(">II", payload[16:24])
        if payload[:6] in {b"GIF87a", b"GIF89a"} and len(payload) >= 10:
            return struct.unpack("<HH", payload[6:10])
        if payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
            if payload[12:16] == b"VP8X" and len(payload) >= 30:
                width = int.from_bytes(payload[24:27], "little") + 1
                height = int.from_bytes(payload[27:30], "little") + 1
                return width, height
        if payload.startswith(b"\xff\xd8"):
            return _jpeg_dimensions(payload)
    except (IndexError, struct.error, ValueError):
        return None
    return None


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    offset = 2
    while offset + 9 < len(data):
        if data[offset] != 0xFF:
            offset += 1
            continue
        marker = data[offset + 1]
        if marker in {0xD8, 0xD9}:
            offset += 2
            continue
        if offset + 4 > len(data):
            return None
        length = int.from_bytes(data[offset + 2:offset + 4], "big")
        if length < 2:
            return None
        if marker in {
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        } and offset + 9 <= len(data):
            height = int.from_bytes(data[offset + 5:offset + 7], "big")
            width = int.from_bytes(data[offset + 7:offset + 9], "big")
            return width, height
        offset += 2 + length
    return None


__all__ = [
    "LocalMetadataMediaAnalyzer",
    "CompositeMediaAnalyzer",
    "TesseractOcrAnalyzer",
    "default_media_analyzer",
    "image_dimensions",
]
