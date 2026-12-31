"""Bounded, redacted JSONL journal and EventBus isolation adapter."""

from __future__ import annotations

from ..core.layout import WorkspaceLayout
import asyncio
import json
import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from krelcode.core.events import EventBus
from krelcode.core.events import AgentEvent
from krelcode.core.redact import SecretRedactor
from krelcode.contracts.content_capture import ContentCapturePolicy
from krelcode.contracts.trace import TraceContext
from krelcode.contracts.observability_metrics import (
    MetricExporterPort,
    MetricObservation,
)

from .models import (
    EventEnvelope,
    LocalLogSink,
    RunManifest,
    StructuredLogHandler,
    log_records_from_event,
    read_log_records,
)
from .projection import EventProjector
from .retention import TraceRetentionPolicy
from .tool_sandbox_metrics import ToolSandboxMetricRecorder


class TraceRunExporterPort(Protocol):
    """Optional external exporter invoked once after the run journal closes."""

    def export_run(
        self,
        manifest: RunManifest,
        events: Sequence[EventEnvelope],
    ) -> bool: ...

    def shutdown(self) -> None: ...


def _read_journal_envelopes(path: Path) -> tuple[EventEnvelope, ...]:
    events: list[EventEnvelope] = []
    for line_number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        payload = json.loads(line)
        if not isinstance(payload, Mapping):
            raise ValueError(f"journal 第 {line_number} 行不是 object")
        events.append(EventEnvelope.from_dict(payload))
    return tuple(events)


def atomic_write_json(path: Path, value: Mapping[str, Any]) -> None:
    """Write one private JSON file atomically."""

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str,
    )
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    encoded = json.dumps(
        record, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str,
    ) + "\n"
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
        os.chmod(path, 0o600)
    except Exception:
        # fdopen owns the descriptor once entered; this branch only documents
        # that every write path must preserve append-only ordering.
        raise


class _JournalWriter:
    def __init__(
        self,
        run_dir: Path,
        manifest: RunManifest,
        *,
        queue_size: int,
        on_write_failure: Optional[Callable[[], None]] = None,
        log_sink: Optional[LocalLogSink] = None,
    ) -> None:
        self.run_dir = Path(run_dir)
        self.events_path = self.run_dir / "events.jsonl"
        self.manifest_path = self.run_dir / "manifest.json"
        self.manifest = manifest
        self.queue: asyncio.Queue[EventEnvelope] = asyncio.Queue(
            maxsize=max(1, int(queue_size)))
        self._worker: Optional[asyncio.Task[None]] = None
        self._closed = False
        self.write_failures = 0
        self.log_write_failures = 0
        self.last_error = ""
        self.last_log_error = ""
        self.on_write_failure = on_write_failure
        self.log_sink = log_sink

    async def start(self) -> None:
        if self._worker is not None:
            return
        await asyncio.to_thread(atomic_write_json, self.manifest_path,
                                self.manifest.to_dict())
        self._worker = asyncio.create_task(
            self._run(), name=f"observability-journal-{self.manifest.run_id}")

    async def submit(self, envelope: EventEnvelope) -> bool:
        if self._closed:
            return False
        if envelope.session_id and not self.manifest.session_id:
            self.manifest = replace(
                self.manifest, session_id=envelope.session_id)
            await asyncio.to_thread(
                atomic_write_json, self.manifest_path, self.manifest.to_dict())
        try:
            self.queue.put_nowait(envelope)
            return True
        except asyncio.QueueFull:
            return False

    async def _run(self) -> None:
        while True:
            envelope = await self.queue.get()
            try:
                if envelope.session_id and not self.manifest.session_id:
                    self.manifest = replace(
                        self.manifest, session_id=envelope.session_id)
                    await asyncio.to_thread(
                        atomic_write_json, self.manifest_path,
                        self.manifest.to_dict())
                await asyncio.to_thread(
                    append_jsonl, self.events_path, envelope.to_dict())
            except Exception as exc:
                self.write_failures += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                if self.on_write_failure is not None:
                    try:
                        self.on_write_failure()
                    except Exception:
                        pass
            else:
                if self.log_sink is not None:
                    try:
                        await asyncio.to_thread(
                            self.log_sink.append_event, envelope)
                    except Exception as exc:
                        self.log_write_failures += 1
                        self.last_log_error = f"{type(exc).__name__}: {exc}"
            finally:
                self.queue.task_done()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._worker is not None:
            try:
                await asyncio.wait_for(self.queue.join(), timeout=5.0)
            except asyncio.TimeoutError:
                self.last_error = "journal drain timeout"
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)


class ObservabilitySink:
    """Non-blocking EventBus subscriber.

    The synchronous handler only projects/redacts/enqueues.  Disk I/O and SSE
    delivery happen outside the Agent critical path.  A full queue, bad event,
    UI disconnect or journal failure is converted into a counter and never
    propagates into ``EventBus.emit``.
    """

    def __init__(
        self,
        workspace_root: Path,
        manifest: RunManifest,
        redactor: SecretRedactor,
        *,
        queue_size: int = 4_096,
        max_string_chars: int = 4_000,
        max_collection_items: int = 100,
        include_text_previews: bool = True,
        capture_policy: Optional[ContentCapturePolicy] = None,
        retention_policy: Optional[TraceRetentionPolicy] = None,
        on_drop: Optional[Callable[[str], None]] = None,
        metric_exporter: Optional[MetricExporterPort] = None,
        trace_exporter: Optional[TraceRunExporterPort] = None,
        log_sink: Optional[LocalLogSink] = None,
    ) -> None:
        safe_run_id = "".join(
            char for char in manifest.run_id
            if char.isalnum() or char in {"-", "_"}
        )
        if not safe_run_id:
            raise ValueError("run_id 必须包含安全字符")
        root = Path(workspace_root).expanduser().resolve()
        self.run_dir = WorkspaceLayout.for_workspace(root).observability_runs / safe_run_id
        self.manifest = manifest
        self.projector = EventProjector(
            manifest.run_id,
            redactor,
            trace_context=(
                TraceContext.from_traceparent(
                    manifest.traceparent,
                    trace_state=manifest.trace_state,
                )
                if manifest.traceparent else None
            ),
            trace_links=manifest.trace_links,
            max_string_chars=max_string_chars,
            max_collection_items=max_collection_items,
            include_text_previews=include_text_previews,
            capture_policy=capture_policy,
        )
        self.metric_exporter = metric_exporter
        self.trace_exporter = trace_exporter
        self.log_sink = log_sink
        self.tool_sandbox_metrics = (
            ToolSandboxMetricRecorder(metric_exporter)
            if metric_exporter is not None else None
        )
        self._writer = _JournalWriter(
            self.run_dir,
            manifest,
            queue_size=queue_size,
            on_write_failure=lambda: self._record_metric(
                "krelcode.observability.write_failures",
                {"kind": "journal"},
            ),
            log_sink=log_sink,
        )
        self.retention_policy = retention_policy
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._sequence = 0
        self.dropped_events = 0
        self.projection_failures = 0
        self.last_error = ""
        self._on_drop = on_drop
        self._started = False
        self._closed = False

    @property
    def run_id(self) -> str:
        return self.manifest.run_id

    @property
    def events_path(self) -> Path:
        return self._writer.events_path

    @property
    def manifest_path(self) -> Path:
        return self._writer.manifest_path

    @property
    def write_failures(self) -> int:
        return self._writer.write_failures

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        try:
            await self._writer.start()
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"

    def attach(self, bus: EventBus) -> None:
        if self._unsubscribe is None:
            self._unsubscribe = bus.subscribe(self.on_event)

    def on_event(self, event: AgentEvent) -> None:
        if self._closed:
            return
        try:
            self._sequence += 1
            envelope = self.projector.project(event, self._sequence)
        except Exception as exc:
            self.projection_failures += 1
            self.last_error = f"projection: {type(exc).__name__}: {exc}"
            self._record_metric(
                "krelcode.observability.projection_failures",
                {"kind": "projection"},
            )
            self._note_drop("projection_error")
            return
        if self.tool_sandbox_metrics is not None:
            self.tool_sandbox_metrics.record(envelope)
        self._enqueue_envelope(envelope)

    async def submit(self, event: AgentEvent) -> bool:
        """Explicit async submission useful for non-EventBus hosts and tests."""
        if self._closed:
            return False
        try:
            self._sequence += 1
            envelope = self.projector.project(event, self._sequence)
            if self.tool_sandbox_metrics is not None:
                self.tool_sandbox_metrics.record(envelope)
            retained = self._retained_envelopes(envelope)
            accepted = True
            for item in retained:
                accepted = await self._writer.submit(item) and accepted
        except Exception as exc:
            self.projection_failures += 1
            self.last_error = f"projection: {type(exc).__name__}: {exc}"
            self._record_metric(
                "krelcode.observability.projection_failures",
                {"kind": "projection"},
            )
            self._note_drop("projection_error")
            return False
        if not accepted:
            self._record_drop("queue_full")
        return accepted

    def _enqueue_envelope(self, envelope: EventEnvelope) -> None:
        for item in self._retained_envelopes(envelope):
            try:
                self._writer.queue.put_nowait(item)
            except asyncio.QueueFull:
                self._record_drop("queue_full")

    def _retained_envelopes(
        self,
        envelope: EventEnvelope,
    ) -> tuple[EventEnvelope, ...]:
        if self.retention_policy is None:
            return (envelope,)
        result = self.retention_policy.process(envelope)
        for _ in range(result.dropped):
            self._record_drop("trace_sampling")
        return result.events

    async def flush(self) -> None:
        if self._started:
            await self._writer.queue.join()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self._started:
            await self._writer.close()
        self.last_error = self._writer.last_error or self.last_error
        if self.trace_exporter is not None:
            await self._export_trace()

    async def _export_trace(self) -> None:
        exporter = self.trace_exporter
        if exporter is None:
            return
        try:
            if self.events_path.is_file():
                events = await asyncio.to_thread(
                    _read_journal_envelopes, self.events_path)
                if events and not exporter.export_run(self.manifest, events):
                    detail = str(
                        getattr(exporter, "last_error", "")
                        or "trace export failed")
                    self.last_error = self.last_error or f"trace export: {detail}"
        except Exception as exc:
            self.last_error = (
                self.last_error
                or f"trace export: {type(exc).__name__}: {exc}")
        finally:
            try:
                exporter.shutdown()
            except Exception as exc:
                self.last_error = (
                    self.last_error
                    or f"trace exporter shutdown: {type(exc).__name__}: {exc}")

    def _record_drop(self, reason: str) -> None:
        self.dropped_events += 1
        self._record_metric(
            "krelcode.observability.events_dropped",
            {"reason": reason, "kind": "journal"},
        )
        self._record_metric(
            "krelcode.observability.sequence_gaps", {})
        self._note_drop(reason)

    def _record_metric(
        self,
        name: str,
        labels: Mapping[str, str],
    ) -> None:
        if self.metric_exporter is None:
            return
        try:
            self.metric_exporter.export(MetricObservation(
                name=name,
                value=1.0,
                labels=labels,
            ))
        except Exception:
            pass

    def _note_drop(self, reason: str) -> None:
        if self._on_drop is None:
            return
        try:
            self._on_drop(reason)
        except Exception:
            pass

    @property
    def dropped(self) -> int:
        return self.dropped_events

    @property
    def is_private_file_mode(self) -> bool:
        try:
            return stat.S_IMODE(self.events_path.stat().st_mode) == 0o600
        except OSError:
            return False


__all__ = [
    "LocalLogSink",
    "ObservabilitySink",
    "StructuredLogHandler",
    "append_jsonl",
    "atomic_write_json",
    "log_records_from_event",
    "read_log_records",
]
