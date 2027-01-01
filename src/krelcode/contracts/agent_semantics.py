"""Canonical cross-framework Agent execution semantics."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from .trace import TraceLink


class AgentSemanticKind(str, Enum):
    RUN = "RUN"
    ENTRY = "ENTRY"
    AGENT = "AGENT"
    WORKFLOW = "WORKFLOW"
    STEP = "STEP"
    LLM = "LLM"
    RETRIEVAL = "RETRIEVAL"
    MEMORY = "MEMORY"
    TOOL = "TOOL"
    INFRASTRUCTURE = "INFRASTRUCTURE"
    GUARDRAIL = "GUARDRAIL"
    COMPACTION = "COMPACTION"
    HITL = "HITL"
    INTERRUPT = "INTERRUPT"


class AgentSemanticStatus(str, Enum):
    STARTED = "started"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DENIED = "denied"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AgentSemanticSpan:
    span_id: str
    parent_span_id: str
    trace_id: str
    kind: AgentSemanticKind | str
    name: str
    status: AgentSemanticStatus | str = AgentSemanticStatus.STARTED
    started_at: float = 0.0
    ended_at: float = 0.0
    input_summary: str = ""
    output_summary: str = ""
    error: str = ""
    attributes: Mapping[str, object] = field(default_factory=dict)
    links: tuple[TraceLink, ...] = ()
    source_event_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", AgentSemanticKind(self.kind))
        object.__setattr__(
            self, "status", AgentSemanticStatus(self.status))
        object.__setattr__(
            self,
            "attributes",
            MappingProxyType(dict(self.attributes)),
        )
        object.__setattr__(self, "links", tuple(self.links))
        object.__setattr__(
            self,
            "source_event_ids",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.source_event_ids
                if str(item).strip()
            )),
        )
        for name in (
            "span_id",
            "parent_span_id",
            "trace_id",
            "name",
            "input_summary",
            "output_summary",
            "error",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.span_id or not self.trace_id or not self.name:
            raise ValueError("semantic span 缺少 span_id/trace_id/name")
        object.__setattr__(
            self, "started_at", max(0.0, float(self.started_at)))
        object.__setattr__(
            self, "ended_at", max(0.0, float(self.ended_at)))

    @property
    def duration_ms(self) -> float | None:
        if self.started_at <= 0 or self.ended_at <= 0:
            return None
        return max(0.0, (self.ended_at - self.started_at) * 1000.0)

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "trace_id": self.trace_id,
            "kind": AgentSemanticKind(self.kind).value,
            "name": self.name,
            "status": AgentSemanticStatus(self.status).value,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": self.duration_ms,
            "input_summary": self.input_summary,
            "output_summary": self.output_summary,
            "error": self.error,
            "attributes": dict(self.attributes),
            "links": [item.to_dict() for item in self.links],
            "source_event_ids": list(self.source_event_ids),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "AgentSemanticSpan":
        attributes = raw.get("attributes")
        links = raw.get("links")
        source_event_ids = raw.get("source_event_ids")
        return cls(
            span_id=str(raw.get("span_id") or ""),
            parent_span_id=str(raw.get("parent_span_id") or ""),
            trace_id=str(raw.get("trace_id") or ""),
            kind=str(raw.get("kind") or ""),
            name=str(raw.get("name") or ""),
            status=str(raw.get("status") or "unknown"),
            started_at=float(str(raw.get("started_at") or 0.0)),
            ended_at=float(str(raw.get("ended_at") or 0.0)),
            input_summary=str(raw.get("input_summary") or ""),
            output_summary=str(raw.get("output_summary") or ""),
            error=str(raw.get("error") or ""),
            attributes=(
                dict(attributes) if isinstance(attributes, Mapping) else {}),
            links=tuple(
                TraceLink.from_dict(item)
                for item in (links if isinstance(links, (list, tuple)) else ())
                if isinstance(item, Mapping)
            ),
            source_event_ids=tuple(
                str(item) for item in (
                    source_event_ids
                    if isinstance(source_event_ids, (list, tuple)) else ()
                )
            ),
        )


@dataclass(frozen=True)
class AgentSemanticTrace:
    trace_id: str
    session_id: str = ""
    spans: tuple[AgentSemanticSpan, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """序列化；``tree`` 对自环/重复 span id 免疫。

        历史数据里出现过「语义 span 复用了事件的 span_id」，导致某个 span 的
        parent 指向自己（或形成 A→B→A）。建树时这种结构会无限递归，把 Web UI
        的 Semantic Trace 接口变成 500。这里把它们降级为根节点 / 跳过重复 id，
        语义上仍然保留在扁平的 ``spans`` 列表里。
        """
        known_ids = {span.span_id for span in self.spans}
        by_parent: dict[str, list[AgentSemanticSpan]] = {}
        for span in self.spans:
            parent = span.parent_span_id
            if not parent or parent == span.span_id or parent not in known_ids:
                parent = ""
            by_parent.setdefault(parent, []).append(span)
        for children in by_parent.values():
            children.sort(key=lambda item: (item.started_at, item.span_id))

        rendered: set[str] = set()

        def render(span: AgentSemanticSpan) -> dict[str, object]:
            rendered.add(span.span_id)
            value = span.to_dict()
            value["children"] = [
                render(child)
                for child in by_parent.get(span.span_id, ())
                if child.span_id not in rendered
            ]
            return value

        tree: list[dict[str, object]] = []
        for item in by_parent.get("", ()):
            if item.span_id in rendered:
                continue
            tree.append(render(item))
        return {
            "trace_id": self.trace_id,
            "session_id": self.session_id,
            "span_count": len(self.spans),
            "spans": [item.to_dict() for item in self.spans],
            "tree": tree,
        }


__all__ = [
    "AgentSemanticKind",
    "AgentSemanticSpan",
    "AgentSemanticStatus",
    "AgentSemanticTrace",
]
