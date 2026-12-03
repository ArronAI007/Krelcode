"""Stable, provider-neutral observability records."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from krelcode.contracts.runtime_release import (
    RUNTIME_RELEASE_SCHEMA_VERSION,
    RuntimeReleaseManifest,
)
from krelcode.contracts.trace import TraceContext, TraceLink

SCHEMA_VERSION = 1


def utc_timestamp() -> float:
    return time.time()


def stable_hash(value: object) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class EventEnvelope:
    """One append-only observability event.

    ``sequence`` is contiguous per run except when the bounded sink queue drops
    events.  Consumers use the gap to identify loss instead of pretending the
    trace is complete.  Payloads are always redacted and size-bounded before
    they reach this object.
    """

    run_id: str
    sequence: int
    timestamp: float
    kind: str
    name: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    source_timestamp: float = 0.0
    observed_at: float = 0.0
    event_id: str = ""
    session_id: str = ""
    turn_id: str = ""
    step: int = 0
    span_id: str = ""
    parent_span_id: str = ""
    trace_id: str = ""
    traceparent: str = ""
    trace_state: Mapping[str, str] = field(default_factory=dict)
    parent_event_id: str = ""
    model_call_id: str = ""
    attempt_id: str = ""
    context_manifest_id: str = ""
    action_id: str = ""
    approval_id: str = ""
    artifact_id: str = ""
    verifier_id: str = ""
    remote_task_id: str = ""
    trace_links: tuple[TraceLink, ...] = ()
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))
        object.__setattr__(
            self, "trace_state", MappingProxyType(dict(self.trace_state)))
        object.__setattr__(
            self,
            "trace_links",
            _trace_links(self.trace_links),
        )
        observed_at = float(self.observed_at or self.timestamp or 0.0)
        source_timestamp = float(
            self.source_timestamp or observed_at or 0.0)
        object.__setattr__(self, "observed_at", observed_at)
        object.__setattr__(self, "source_timestamp", source_timestamp)
        if not self.timestamp:
            object.__setattr__(self, "timestamp", observed_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "run_id": self.run_id,
            "sequence": self.sequence,
            "timestamp": self.timestamp,
            "source_timestamp": self.source_timestamp,
            "observed_at": self.observed_at,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "step": self.step,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "trace_id": self.trace_id,
            "traceparent": self.traceparent,
            "trace_state": dict(self.trace_state),
            "parent_event_id": self.parent_event_id,
            "model_call_id": self.model_call_id,
            "attempt_id": self.attempt_id,
            "context_manifest_id": self.context_manifest_id,
            "action_id": self.action_id,
            "approval_id": self.approval_id,
            "artifact_id": self.artifact_id,
            "verifier_id": self.verifier_id,
            "remote_task_id": self.remote_task_id,
            "trace_links": [item.to_dict() for item in self.trace_links],
            "kind": self.kind,
            "name": self.name,
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "EventEnvelope":
        payload = raw.get("payload") or {}
        trace_state_raw = raw.get("trace_state")
        trace_state = (
            dict(trace_state_raw)
            if isinstance(trace_state_raw, Mapping) else {})
        return cls(
            run_id=str(raw.get("run_id") or ""),
            sequence=int(raw.get("sequence") or 0),
            timestamp=float(raw.get("timestamp") or 0.0),
            kind=str(raw.get("kind") or "unknown"),
            name=str(raw.get("name") or "unknown"),
            payload=dict(payload) if isinstance(payload, Mapping) else {},
            source_timestamp=float(raw.get("source_timestamp") or 0.0),
            observed_at=float(raw.get("observed_at") or 0.0),
            event_id=str(raw.get("event_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            turn_id=str(raw.get("turn_id") or ""),
            step=int(raw.get("step") or 0),
            span_id=str(raw.get("span_id") or ""),
            parent_span_id=str(raw.get("parent_span_id") or ""),
            trace_id=str(raw.get("trace_id") or ""),
            traceparent=str(raw.get("traceparent") or ""),
            trace_state={
                str(key): str(value)
                for key, value in trace_state.items()
            },
            parent_event_id=str(raw.get("parent_event_id") or ""),
            model_call_id=str(raw.get("model_call_id") or ""),
            attempt_id=str(raw.get("attempt_id") or ""),
            context_manifest_id=str(raw.get("context_manifest_id") or ""),
            action_id=str(raw.get("action_id") or ""),
            approval_id=str(raw.get("approval_id") or ""),
            artifact_id=str(raw.get("artifact_id") or ""),
            verifier_id=str(raw.get("verifier_id") or ""),
            remote_task_id=str(raw.get("remote_task_id") or ""),
            trace_links=_trace_links(raw.get("trace_links")),
            schema_version=int(raw.get("schema_version") or SCHEMA_VERSION),
        )


@dataclass(frozen=True)
class RunManifest:
    """Immutable identity and experiment context frozen at run start."""

    run_id: str
    started_at: float
    workspace_root: str
    code_version: str
    provider: str
    model: str
    run_mode: str
    permission_mode: str
    config_hash: str
    tool_catalog_hash: str
    tool_names: tuple[str, ...] = ()
    session_id: str = ""
    experiment_id: str = ""
    experiment_name: str = ""
    experiment_hash: str = ""
    experiment_knobs: Mapping[str, object] = field(default_factory=dict)
    runtime_release: Mapping[str, object] | RuntimeReleaseManifest | None = None
    trace_id: str = ""
    traceparent: str = ""
    trace_state: Mapping[str, str] = field(default_factory=dict)
    trace_links: tuple[TraceLink, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "tool_names", tuple(self.tool_names))
        object.__setattr__(
            self,
            "trace_links",
            _trace_links(self.trace_links),
        )
        object.__setattr__(
            self, "experiment_knobs",
            MappingProxyType(dict(self.experiment_knobs)))
        release = self.runtime_release
        if isinstance(release, Mapping):
            release = RuntimeReleaseManifest.from_dict(release)
        object.__setattr__(self, "runtime_release", release)
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))
        if self.traceparent:
            trace = TraceContext.from_traceparent(
                self.traceparent, trace_state=self.trace_state)
            trace_id = trace.trace_id
            traceparent = trace.traceparent
        else:
            trace = TraceContext.new_root(seed=self.run_id)
            trace_id = trace.trace_id
            traceparent = trace.traceparent
        object.__setattr__(
            self, "trace_id", str(self.trace_id or trace_id))
        object.__setattr__(self, "traceparent", traceparent)
        object.__setattr__(
            self, "trace_state",
            MappingProxyType(dict(self.trace_state) or dict(trace.trace_state)),
        )

    @property
    def manifest_hash(self) -> str:
        return stable_hash(self.to_dict(include_hash=False))

    def to_dict(self, *, include_hash: bool = True) -> dict[str, Any]:
        record: dict[str, Any] = {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "workspace_root": self.workspace_root,
            "code_version": self.code_version,
            "provider": self.provider,
            "model": self.model,
            "run_mode": self.run_mode,
            "permission_mode": self.permission_mode,
            "config_hash": self.config_hash,
            "tool_catalog_hash": self.tool_catalog_hash,
            "tool_names": list(self.tool_names),
            "session_id": self.session_id,
            "experiment_id": self.experiment_id,
            "experiment_name": self.experiment_name,
            "experiment_hash": self.experiment_hash,
            "experiment_knobs": dict(self.experiment_knobs),
            "runtime_release": (
                self.runtime_release.to_dict()
                if isinstance(self.runtime_release, RuntimeReleaseManifest)
                else None
            ),
            "runtime_release_id": (
                self.runtime_release.release_id
                if isinstance(self.runtime_release, RuntimeReleaseManifest)
                else ""
            ),
            "runtime_release_hash": (
                self.runtime_release.release_hash
                if isinstance(self.runtime_release, RuntimeReleaseManifest)
                else ""
            ),
            "trace_id": self.trace_id,
            "traceparent": self.traceparent,
            "trace_state": dict(self.trace_state),
            "trace_links": [item.to_dict() for item in self.trace_links],
            "metadata": dict(self.metadata),
        }
        if include_hash:
            record["manifest_hash"] = self.manifest_hash
        return record

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "RunManifest":
        names = raw.get("tool_names") or ()
        knobs = raw.get("experiment_knobs") or {}
        metadata = raw.get("metadata") or {}
        release = raw.get("runtime_release")
        trace_state = raw.get("trace_state")
        trace_links = raw.get("trace_links")
        return cls(
            run_id=str(raw.get("run_id") or ""),
            started_at=float(raw.get("started_at") or 0.0),
            workspace_root=str(raw.get("workspace_root") or ""),
            code_version=str(raw.get("code_version") or ""),
            provider=str(raw.get("provider") or ""),
            model=str(raw.get("model") or ""),
            run_mode=str(raw.get("run_mode") or ""),
            permission_mode=str(raw.get("permission_mode") or ""),
            config_hash=str(raw.get("config_hash") or ""),
            tool_catalog_hash=str(raw.get("tool_catalog_hash") or ""),
            tool_names=tuple(str(item) for item in names)
            if isinstance(names, (list, tuple)) else (),
            session_id=str(raw.get("session_id") or ""),
            experiment_id=str(raw.get("experiment_id") or ""),
            experiment_name=str(raw.get("experiment_name") or ""),
            experiment_hash=str(raw.get("experiment_hash") or ""),
            experiment_knobs=dict(knobs) if isinstance(knobs, Mapping) else {},
            runtime_release=(
                RuntimeReleaseManifest.from_dict(release)
                if isinstance(release, Mapping) else None
            ),
            trace_id=str(raw.get("trace_id") or ""),
            traceparent=str(raw.get("traceparent") or ""),
            trace_state=(
                dict(trace_state)
                if isinstance(trace_state, Mapping) else {}),
            trace_links=_trace_links(trace_links),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
            schema_version=int(raw.get("schema_version") or SCHEMA_VERSION),
        )


def _trace_links(value: object) -> tuple[TraceLink, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    output: list[TraceLink] = []
    for item in value:
        if isinstance(item, TraceLink):
            output.append(item)
        elif isinstance(item, Mapping):
            try:
                output.append(TraceLink.from_dict(item))
            except (TypeError, ValueError):
                continue
    return tuple(output)


__all__ = [
    "EventEnvelope",
    "RunManifest",
    "RuntimeReleaseManifest",
    "SCHEMA_VERSION",
    "RUNTIME_RELEASE_SCHEMA_VERSION",
    "stable_hash",
    "utc_timestamp",
]
