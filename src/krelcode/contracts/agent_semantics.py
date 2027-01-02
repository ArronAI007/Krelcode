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


class AgentSemanticRole(str, Enum):
    """Structural role of a canonical semantic span."""

    CONTAINER = "container"
    OPERATION = "operation"
    INFRASTRUCTURE = "infrastructure"


CONTAINER_SPAN_KINDS = frozenset({
    AgentSemanticKind.RUN,
    AgentSemanticKind.ENTRY,
    AgentSemanticKind.AGENT,
    AgentSemanticKind.WORKFLOW,
    AgentSemanticKind.STEP,
})
OPERATION_SPAN_KINDS = frozenset({
    AgentSemanticKind.LLM,
    AgentSemanticKind.TOOL,
    AgentSemanticKind.RETRIEVAL,
    AgentSemanticKind.MEMORY,
    AgentSemanticKind.GUARDRAIL,
    AgentSemanticKind.COMPACTION,
    AgentSemanticKind.HITL,
    AgentSemanticKind.INTERRUPT,
})
INFRASTRUCTURE_SPAN_KINDS = frozenset({AgentSemanticKind.INFRASTRUCTURE})


def semantic_kind_role(
    kind: AgentSemanticKind | str,
) -> AgentSemanticRole:
    """Return the structural role; unknown kinds fail closed as infrastructure."""
    value = AgentSemanticKind(kind)
    if value in CONTAINER_SPAN_KINDS:
        return AgentSemanticRole.CONTAINER
    if value in OPERATION_SPAN_KINDS:
        return AgentSemanticRole.OPERATION
    return AgentSemanticRole.INFRASTRUCTURE


def semantic_span_subtype(
    kind: AgentSemanticKind | str,
    name: str,
    attributes: Mapping[str, object] | None = None,
) -> str:
    """Return a stable subtype for broad operation kinds.

    The canonical enum stays closed; subtype carries finer-grained meaning
    without changing existing wire values or OTel operation names.
    """
    value = AgentSemanticKind(kind)
    normalized = str(name or "").strip().lower().replace("_", ".").replace(" ", ".")
    attrs = attributes or {}
    if value is AgentSemanticKind.GUARDRAIL:
        if "security" in normalized:
            return "security_decision"
        if "permission" in normalized:
            return "permission"
        if "hook" in normalized:
            return "hook"
        if "middleware" in normalized:
            return "middleware"
        if "acceptance" in normalized:
            return "acceptance"
        return "guardrail"
    if value is AgentSemanticKind.HITL:
        if "approval" in normalized:
            return "approval"
        if "user.input" in normalized or "input" in normalized:
            return "user_input"
        return "hitl"
    if value is AgentSemanticKind.MEMORY:
        for key in ("memory_operation", "operation", "action"):
            candidate = str(attrs.get(key) or "").strip().lower()
            if candidate:
                normalized = f"{normalized}.{candidate.replace('_', '.')}"
                break
        if "load" in normalized or "read" in normalized or "recall" in normalized:
            return "load"
        if "search" in normalized or "retrieve" in normalized:
            return "search"
        if "candidate" in normalized:
            return "candidate"
        if (
            "write" in normalized or "written" in normalized
            or "store" in normalized or "save" in normalized
        ):
            return "write"
        if "forget" in normalized or "delete" in normalized or "remove" in normalized:
            return "forget"
        if "governance" in normalized or "review" in normalized or "accept" in normalized:
            return "governance"
        return "memory"
    return ""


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

    @property
    def role(self) -> AgentSemanticRole:
        return semantic_kind_role(self.kind)

    @property
    def subtype(self) -> str:
        return semantic_span_subtype(self.kind, self.name, self.attributes)

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "trace_id": self.trace_id,
            "kind": AgentSemanticKind(self.kind).value,
            "role": self.role.value,
            "subtype": self.subtype,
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
            "view": {"view_kind": "canonical", "schema_version": "agent-semantic-trace-v1", "source": "agent_semantic_trace", "canonical_source": "observability_events", "derived": False, "lossy": False, "authoritative": True, "truncated": False, "event_cursor": 0, "event_count": len(self.spans), "filters": {}},
        }




@dataclass(frozen=True)
class BusinessFlowStage:
    """One business-meaningful stage inside a business flow."""

    stage_id: str
    span_id: str
    name: str
    kind: str
    role: str = AgentSemanticRole.OPERATION.value
    subtype: str = ""
    status: str = "unknown"
    started_at: float = 0.0
    ended_at: float = 0.0
    input_summary: str = ""
    output_summary: str = ""
    error: str = ""
    attributes: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "attributes", MappingProxyType(dict(self.attributes)))
        for name in (
            "stage_id", "span_id", "name", "kind", "role", "subtype",
            "status", "input_summary", "output_summary", "error",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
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
            "stage_id": self.stage_id,
            "span_id": self.span_id,
            "name": self.name,
            "kind": self.kind,
            "role": self.role,
            "subtype": self.subtype,
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": self.duration_ms,
            "input_summary": self.input_summary,
            "output_summary": self.output_summary,
            "error": self.error,
            "attributes": dict(self.attributes),
        }


@dataclass(frozen=True)
class BusinessFlow:
    """A business-flow view over one or more semantic ENTRY (turn) spans.

    This is a derived, read-only projection: technical semantic spans remain
    the source of truth and ``stages`` keep their ``span_id`` for drill-down.
    """

    flow_id: str
    name: str
    session_id: str = ""
    run_id: str = ""
    trace_id: str = ""
    turn_id: str = ""
    turn_ids: tuple[str, ...] = ()
    workflow_id: str = ""
    task_id: str = ""
    task_type: str = ""
    status: str = "unknown"
    started_at: float = 0.0
    ended_at: float = 0.0
    stages: tuple[BusinessFlowStage, ...] = ()
    attributes: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "attributes", MappingProxyType(dict(self.attributes)))
        object.__setattr__(
            self, "stages", tuple(self.stages))
        turns = tuple(dict.fromkeys(
            str(item).strip() for item in self.turn_ids if str(item).strip()))
        if not turns and self.turn_id:
            turns = (self.turn_id,)
        object.__setattr__(self, "turn_ids", turns)
        for name in (
            "flow_id", "name", "session_id", "run_id", "trace_id",
            "turn_id", "workflow_id", "task_id", "task_type", "status",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.turn_id and turns:
            object.__setattr__(self, "turn_id", turns[0])
        object.__setattr__(
            self, "started_at", max(0.0, float(self.started_at)))
        object.__setattr__(
            self, "ended_at", max(0.0, float(self.ended_at)))

    @property
    def duration_ms(self) -> float | None:
        if self.started_at <= 0 or self.ended_at <= 0:
            return None
        return max(0.0, (self.ended_at - self.started_at) * 1000.0)

    @property
    def stage_count(self) -> int:
        return len(self.stages)

    def to_dict(self) -> dict[str, object]:
        return {
            "flow_id": self.flow_id,
            "name": self.name,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "turn_id": self.turn_id,
            "turn_ids": list(self.turn_ids),
            "workflow_id": self.workflow_id,
            "task_id": self.task_id,
            "task_type": self.task_type,
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": self.duration_ms,
            "stage_count": self.stage_count,
            "stages": [stage.to_dict() for stage in self.stages],
            "attributes": dict(self.attributes),
        }


@dataclass(frozen=True)
class BusinessFlowReport:
    """Read-only collection of business flows, optionally scoped to a session."""

    session_id: str = ""
    run_id: str = ""
    flows: tuple[BusinessFlow, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "flows", tuple(self.flows))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "flow_count": len(self.flows),
            "flows": [flow.to_dict() for flow in self.flows],
            "metadata": {
                "read_only_projection": True,
                "source": "agent_semantic_trace",
                "session_is_correlation_dimension": True,
                "stages_drill_down_to_semantic_span": True,
                **dict(self.metadata),
            },
        }


@dataclass(frozen=True)
class SpanHealthScore:
    """Derived, explainable health score for one canonical semantic span."""

    span_id: str
    kind: str
    name: str
    status: str = "unknown"
    score: float = 0.0
    grade: str = "critical"
    severity: str = "critical"
    dimensions: Mapping[str, float] = field(default_factory=dict)
    penalties: tuple[Mapping[str, object], ...] = ()
    flags: tuple[str, ...] = ()
    coverage: str = "full"
    policy_version: str = "span-health-v1"

    def __post_init__(self) -> None:
        for name in (
            "span_id", "kind", "name", "status", "grade",
            "severity", "coverage", "policy_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "score", max(0.0, min(100.0, float(self.score))))
        object.__setattr__(self, "dimensions", MappingProxyType({
            str(key): max(0.0, min(100.0, float(value)))
            for key, value in dict(self.dimensions).items()
        }))
        object.__setattr__(self, "penalties", tuple(
            MappingProxyType(dict(item))
            for item in self.penalties if isinstance(item, Mapping)
        ))
        object.__setattr__(
            self, "flags", tuple(dict.fromkeys(
                str(item).strip() for item in self.flags if str(item).strip())))
        if self.coverage not in {"full", "partial", "missing"}:
            object.__setattr__(self, "coverage", "partial")

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "kind": self.kind,
            "name": self.name,
            "status": self.status,
            "score": round(self.score, 1),
            "grade": self.grade,
            "severity": self.severity,
            "dimensions": {
                key: round(value, 1)
                for key, value in self.dimensions.items()
            },
            "penalties": [dict(item) for item in self.penalties],
            "flags": list(self.flags),
            "coverage": self.coverage,
            "policy_version": self.policy_version,
        }


@dataclass(frozen=True)
class TraceDiffStage:
    """Comparable stage/evidence extracted from one semantic trace."""

    stage_id: str
    span_id: str
    name: str
    kind: str
    role: str = "operation"
    subtype: str = ""
    status: str = "unknown"
    started_at: float = 0.0
    ended_at: float = 0.0
    input_summary: str = ""
    output_summary: str = ""
    error: str = ""
    source_event_ids: tuple[str, ...] = ()
    attributes: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "attributes", MappingProxyType(dict(self.attributes)))
        object.__setattr__(
            self, "source_event_ids",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.source_event_ids
                if str(item).strip())))
        for name in (
            "stage_id", "span_id", "name", "kind", "role", "subtype",
            "status", "input_summary", "output_summary", "error",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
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
            "stage_id": self.stage_id,
            "span_id": self.span_id,
            "name": self.name,
            "kind": self.kind,
            "role": self.role,
            "subtype": self.subtype,
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": self.duration_ms,
            "input_summary": self.input_summary,
            "output_summary": self.output_summary,
            "error": self.error,
            "source_event_ids": list(self.source_event_ids),
            "attributes": dict(self.attributes),
        }


@dataclass(frozen=True)
class TraceDiffComparability:
    success_run_id: str = ""
    failed_run_id: str = ""
    success_trace_id: str = ""
    failed_trace_id: str = ""
    same_session: bool = False
    same_workflow: bool = False
    same_input: bool = False
    same_task_type: bool = False
    success_status: str = ""
    failed_status: str = ""
    success_business_status: str = ""
    failed_business_status: str = ""
    success_input_fingerprint: str = ""
    failed_input_fingerprint: str = ""
    config_differences: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    comparable: bool = True

    def __post_init__(self) -> None:
        for name in (
            "success_run_id", "failed_run_id", "success_trace_id",
            "failed_trace_id", "success_status", "failed_status",
            "success_business_status", "failed_business_status",
            "success_input_fingerprint", "failed_input_fingerprint",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "config_differences",
            tuple(str(item) for item in self.config_differences))
        object.__setattr__(
            self, "warnings", tuple(str(item) for item in self.warnings))
        object.__setattr__(self, "comparable", bool(self.comparable))

    def to_dict(self) -> dict[str, object]:
        return {
            "success_run_id": self.success_run_id,
            "failed_run_id": self.failed_run_id,
            "success_trace_id": self.success_trace_id,
            "failed_trace_id": self.failed_trace_id,
            "same_session": self.same_session,
            "same_workflow": self.same_workflow,
            "same_input": self.same_input,
            "same_task_type": self.same_task_type,
            "success_status": self.success_status,
            "failed_status": self.failed_status,
            "success_business_status": self.success_business_status,
            "failed_business_status": self.failed_business_status,
            "success_input_fingerprint": self.success_input_fingerprint,
            "failed_input_fingerprint": self.failed_input_fingerprint,
            "config_differences": list(self.config_differences),
            "warnings": list(self.warnings),
            "comparable": self.comparable,
        }


@dataclass(frozen=True)
class TraceDiffPair:
    index: int = 0
    relation: str = "match"
    success: TraceDiffStage | None = None
    failed: TraceDiffStage | None = None
    divergence_type: str = ""
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "index", max(0, int(self.index)))
        object.__setattr__(self, "relation", str(self.relation or "match"))
        object.__setattr__(
            self, "divergence_type", str(self.divergence_type or ""))
        object.__setattr__(
            self, "reasons", tuple(str(item) for item in self.reasons))

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "relation": self.relation,
            "success": self.success.to_dict() if self.success else None,
            "failed": self.failed.to_dict() if self.failed else None,
            "divergence_type": self.divergence_type,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class TraceDiffDivergence:
    index: int = 0
    type: str = ""
    reason: str = ""
    causal: bool = False
    confidence: float = 0.0
    success: TraceDiffStage | None = None
    failed: TraceDiffStage | None = None
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "index", max(0, int(self.index)))
        object.__setattr__(self, "type", str(self.type or ""))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(self, "causal", bool(self.causal))
        object.__setattr__(
            self, "confidence", max(0.0, min(1.0, float(self.confidence))))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "type": self.type,
            "reason": self.reason,
            "causal": self.causal,
            "confidence": self.confidence,
            "success": self.success.to_dict() if self.success else None,
            "failed": self.failed.to_dict() if self.failed else None,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class TraceDiffReport:
    success_run_id: str = ""
    failed_run_id: str = ""
    success_trace_id: str = ""
    failed_trace_id: str = ""
    comparability: TraceDiffComparability = field(
        default_factory=TraceDiffComparability)
    alignments: tuple[TraceDiffPair, ...] = ()
    shared_prefix: tuple[TraceDiffPair, ...] = ()
    divergence: TraceDiffDivergence | None = None
    failure_propagation: tuple[TraceDiffStage, ...] = ()
    only_in_success: tuple[TraceDiffPair, ...] = ()
    only_in_failed: tuple[TraceDiffPair, ...] = ()
    changed: tuple[TraceDiffPair, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("alignments", "shared_prefix", "failure_propagation",
                     "only_in_success", "only_in_failed", "changed"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "success_run_id": self.success_run_id,
            "failed_run_id": self.failed_run_id,
            "success_trace_id": self.success_trace_id,
            "failed_trace_id": self.failed_trace_id,
            "comparability": self.comparability.to_dict(),
            "alignments": [item.to_dict() for item in self.alignments],
            "shared_prefix": [item.to_dict() for item in self.shared_prefix],
            "divergence": (
                self.divergence.to_dict() if self.divergence else None),
            "failure_propagation": [
                item.to_dict() for item in self.failure_propagation],
            "diff": {
                "only_in_success": [
                    item.to_dict() for item in self.only_in_success],
                "only_in_failed": [
                    item.to_dict() for item in self.only_in_failed],
                "changed": [item.to_dict() for item in self.changed],
            },
            "metadata": dict(self.metadata),
        }


__all__ = [
    "AgentSemanticKind",
    "AgentSemanticRole",
    "AgentSemanticSpan",
    "AgentSemanticStatus",
    "AgentSemanticTrace",
    "BusinessFlow",
    "BusinessFlowReport",
    "BusinessFlowStage",
    "CONTAINER_SPAN_KINDS",
    "SpanHealthScore",
    "TraceDiffComparability",
    "TraceDiffDivergence",
    "TraceDiffPair",
    "TraceDiffReport",
    "TraceDiffStage",
    "INFRASTRUCTURE_SPAN_KINDS",
    "OPERATION_SPAN_KINDS",
    "semantic_kind_role",
    "semantic_span_subtype",
]
