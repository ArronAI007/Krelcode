"""Draft span builder used by the semantic-trace projection."""


from dataclasses import dataclass, field
from typing import Mapping
from ..contracts.agent_semantics import AgentSemanticKind, AgentSemanticSpan, AgentSemanticStatus
from ..contracts.trace import TraceLink


@dataclass
class _Draft:
    span_id: str
    parent_span_id: str
    trace_id: str
    kind: AgentSemanticKind
    name: str
    status: AgentSemanticStatus = AgentSemanticStatus.STARTED
    started_at: float = 0.0
    ended_at: float = 0.0
    input_summary: str = ""
    output_summary: str = ""
    error: str = ""
    attributes: dict[str, object] = field(default_factory=dict)
    links: list[TraceLink] = field(default_factory=list)
    source_event_ids: list[str] = field(default_factory=list)

    def close(
        self,
        timestamp: float,
        status: AgentSemanticStatus,
        *,
        source_event_id: str = "",
        input_summary: str | None = None,
        output_summary: str | None = None,
        error: str | None = None,
        attributes: Mapping[str, object] | None = None,
    ) -> None:
        self.ended_at = max(self.started_at, float(timestamp or 0.0))
        self.status = status
        if source_event_id:
            self.source_event_ids.append(source_event_id)
        if input_summary is not None:
            self.input_summary = str(input_summary)
        if output_summary is not None:
            self.output_summary = str(output_summary)
        if error is not None:
            self.error = str(error)
        if attributes:
            self.attributes.update(dict(attributes))

    def freeze(self) -> AgentSemanticSpan:
        return AgentSemanticSpan(
            span_id=self.span_id,
            parent_span_id=self.parent_span_id,
            trace_id=self.trace_id,
            kind=self.kind,
            name=self.name,
            status=self.status,
            started_at=self.started_at,
            ended_at=self.ended_at,
            input_summary=self.input_summary,
            output_summary=self.output_summary,
            error=self.error,
            attributes=dict(self.attributes),
            links=tuple(self.links),
            source_event_ids=tuple(self.source_event_ids),
        )
