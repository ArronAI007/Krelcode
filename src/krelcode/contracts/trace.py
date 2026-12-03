"""W3C-compatible trace context and explicit causal references."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, TypeVar

from ..core.trace_ids import new_span_id, new_trace_seed


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    span_id: str
    parent_span_id: str = ""
    trace_flags: int = 1
    trace_state: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        trace_id = str(self.trace_id or "").lower()
        span_id = str(self.span_id or "").lower()
        parent_span_id = str(self.parent_span_id or "").lower()
        if len(trace_id) != 32 or not _hex(trace_id):
            raise ValueError("trace_id 必须是 32 位十六进制")
        if trace_id == "0" * 32:
            raise ValueError("trace_id 不能全为 0")
        if len(span_id) != 16 or not _hex(span_id):
            raise ValueError("span_id 必须是 16 位十六进制")
        if span_id == "0" * 16:
            raise ValueError("span_id 不能全为 0")
        if parent_span_id and (
            len(parent_span_id) != 16 or not _hex(parent_span_id)
        ):
            raise ValueError("parent_span_id 必须是 16 位十六进制")
        object.__setattr__(self, "trace_id", trace_id)
        object.__setattr__(self, "span_id", span_id)
        object.__setattr__(self, "parent_span_id", parent_span_id)
        object.__setattr__(self, "trace_flags", int(self.trace_flags) & 0xFF)
        object.__setattr__(
            self,
            "trace_state",
            MappingProxyType({
                str(key): str(value)
                for key, value in self.trace_state.items()
            }),
        )

    @classmethod
    def new_root(cls, *, seed: str = "") -> "TraceContext":
        digest = hashlib.sha256(
            (seed or new_trace_seed()).encode("utf-8")).hexdigest()
        span_digest = hashlib.sha256(
            f"{digest}:span".encode("utf-8")).hexdigest()
        return cls(
            trace_id=digest[:32],
            span_id=span_digest[:16],
            trace_flags=1,
        )

    def child(
        self,
        *,
        span_id: str = "",
        trace_state: Mapping[str, str] | None = None,
    ) -> "TraceContext":
        child_span = span_id or hashlib.sha256(
            f"{self.trace_id}:{self.span_id}:{new_span_id()}".encode(
                "utf-8"
            )
        ).hexdigest()[:16]
        return TraceContext(
            trace_id=self.trace_id,
            span_id=child_span,
            parent_span_id=self.span_id,
            trace_flags=self.trace_flags,
            trace_state=(
                self.trace_state if trace_state is None else trace_state),
        )

    @classmethod
    def from_traceparent(
        cls,
        traceparent: str,
        *,
        trace_state: Mapping[str, str] | None = None,
    ) -> "TraceContext":
        parts = str(traceparent or "").strip().split("-")
        if len(parts) != 4 or parts[0] != "00":
            raise ValueError("traceparent 不是有效的 W3C 格式")
        try:
            flags = int(parts[3], 16)
        except ValueError as exc:
            raise ValueError("traceparent flags 无效") from exc
        return cls(
            trace_id=parts[1],
            span_id=parts[2],
            trace_flags=flags,
            trace_state=trace_state or {},
        )

    @property
    def traceparent(self) -> str:
        return (
            f"00-{self.trace_id}-{self.span_id}-"
            f"{self.trace_flags:02x}"
        )

    def with_parent(self, parent_span_id: str) -> "TraceContext":
        return TraceContext(
            trace_id=self.trace_id,
            span_id=self.span_id,
            parent_span_id=parent_span_id,
            trace_flags=self.trace_flags,
            trace_state=self.trace_state,
        )


_TraceLinkT = TypeVar("_TraceLinkT", bound="TraceLink")


@dataclass(frozen=True)
class TraceLink:
    """A W3C trace link for resumed or otherwise related execution."""

    trace_id: str
    span_id: str
    relation: str = "related"
    attributes: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "trace_id", str(self.trace_id or "").lower())
        object.__setattr__(
            self, "span_id", str(self.span_id or "").lower())
        if (
            len(self.trace_id) != 32
            or not _hex(self.trace_id)
            or self.trace_id == "0" * 32
        ):
            raise ValueError("TraceLink.trace_id 必须是有效 W3C trace ID")
        if (
            len(self.span_id) != 16
            or not _hex(self.span_id)
            or self.span_id == "0" * 16
        ):
            raise ValueError("TraceLink.span_id 必须是有效 W3C span ID")
        object.__setattr__(
            self,
            "relation",
            str(self.relation or "related").strip(),
        )
        object.__setattr__(
            self,
            "attributes",
            MappingProxyType({
                str(key): value
                for key, value in self.attributes.items()
            }),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "relation": self.relation,
            "attributes": dict(self.attributes),
        }

    @classmethod
    def from_dict(cls: "type[_TraceLinkT]", raw: Mapping[str, object]) -> "_TraceLinkT":
        attributes = raw.get("attributes")
        return cls(
            trace_id=str(raw.get("trace_id") or ""),
            span_id=str(raw.get("span_id") or ""),
            relation=str(raw.get("relation") or "related"),
            attributes=(
                dict(attributes) if isinstance(attributes, Mapping) else {}),
        )


@dataclass(frozen=True)
class CausalRefs:
    parent_event_id: str = ""
    model_call_id: str = ""
    attempt_id: str = ""
    context_manifest_id: str = ""
    action_id: str = ""
    approval_id: str = ""
    artifact_id: str = ""
    verifier_id: str = ""
    remote_task_id: str = ""

    def __post_init__(self) -> None:
        for name in (
            "parent_event_id",
            "model_call_id",
            "attempt_id",
            "context_manifest_id",
            "action_id",
            "approval_id",
            "artifact_id",
            "verifier_id",
            "remote_task_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())

    def as_dict(self) -> dict[str, str]:
        return {
            "parent_event_id": self.parent_event_id,
            "model_call_id": self.model_call_id,
            "attempt_id": self.attempt_id,
            "context_manifest_id": self.context_manifest_id,
            "action_id": self.action_id,
            "approval_id": self.approval_id,
            "artifact_id": self.artifact_id,
            "verifier_id": self.verifier_id,
            "remote_task_id": self.remote_task_id,
        }


def _hex(value: str) -> bool:
    return bool(value) and all(char in "0123456789abcdef" for char in value)


__all__ = ["CausalRefs", "TraceContext", "TraceLink"]
