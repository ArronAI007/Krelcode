"""Context, compaction and memory lifecycle events."""


from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Optional, Tuple
from .context_usage import ContextUsageSnapshot

from krelcode.core.events import AgentEvent


@dataclass(frozen=True)
class ContextMicrocompacted(AgentEvent):
    """Old tool results were deterministically summarized/referenced.

    The event carries only accounting metadata; no tool output or working
    context text is exposed to recorder, stream-json or UI subscribers.
    """

    trigger: str = "manual"
    before_tokens: int = 0
    after_tokens: int = 0
    compacted_count: int = 0
    preserved_count: int = 0
    protected_count: int = 0
    summarized_count: int = 0
    referenced_count: int = 0
    deduped_count: int = 0
    deduped_saved_tokens: int = 0


@dataclass(frozen=True)
class ContextCompressed(AgentEvent):
    """历史被结构化摘要压缩，并保留可审计的交接元数据。"""
    before_tokens: int
    after_tokens: int
    strategy: str = "structured_summary"
    summary_source: str = "model"
    generation: int = 0
    high_watermark_tokens: int = 0
    low_watermark_tokens: int = 0
    source_savings: Tuple[Tuple[str, int], ...] = ()
    checkpoint_id: str = ""
    summary: str = ""
    summary_attempt: Mapping[str, object] = field(default_factory=dict)
    # 覆盖事实：省略/截断必须可见（不得只写日志）
    omitted_messages: int = 0
    truncated_messages: int = 0
    chunk_count: int = 0
    # 摘要用了哪个模型（source: main | configured | fallback）
    summary_model: str = ""
    summary_model_source: str = "main"
    summary_tokens: int = 0


@dataclass(frozen=True)
class CompactionRehydrated(AgentEvent):
    """Content-light report for post-compaction context restoration."""

    trigger: str = "auto"
    generation: int = 0
    report_digest: str = ""
    files: Tuple[str, ...] = ()
    skills: Tuple[str, ...] = ()
    omitted_files: Tuple[Mapping[str, object], ...] = ()
    omitted_skills: Tuple[Mapping[str, object], ...] = ()
    file_tokens: int = 0
    skill_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True)
class CompactionValidated(AgentEvent):
    """Structured quality report for one compacted context."""

    quality: Mapping[str, object]


@dataclass(frozen=True)
class ContextCheckpointCreated(AgentEvent):
    """A full resume/fork context checkpoint was persisted.

    The event carries identifiers, counts and hashes only. Full history,
    Working Context bodies and memory text remain in the workspace-local
    checkpoint store and are never copied into UI or stream-json channels.
    """

    checkpoint_id: str
    session_id: str = ""
    turn_id: str = ""
    phase: str = "end"
    history_hash: str = ""
    file_count: int = 0
    memory_count: int = 0
    compact_checkpoint_id: str = ""
    context_plan_hash: str = ""


@dataclass(frozen=True)
class ContextAssembled(AgentEvent):
    """一次真实模型请求的上下文组装快照。

    快照只包含 token 分项、缓存边界和哈希，不携带 Prompt 正文。
    """
    snapshot: ContextUsageSnapshot
    ledger: Optional[Mapping[str, object]] = None


@dataclass(frozen=True)
class ContextManifestCreated(AgentEvent):
    """One content-light manifest for one final model call."""

    manifest: Mapping[str, object]


@dataclass(frozen=True)
class ContextWarning(AgentEvent):
    """One context source failed or contributed invalid layers.

    Isolation is the point: the turn continues, but the failure has to be
    observable. Only the source name and a bounded error code/type are kept;
    source bodies and exception messages may contain secrets.
    """

    source: str
    error: str


@dataclass(frozen=True)
class ContextDropped(AgentEvent):
    """Budget or scope filtering omitted one or more context sources.

    Only stable source identifiers and accounting metadata are exposed. The
    omitted source bodies remain in the workspace-local stores.
    """

    items: Tuple[str, ...] = ()
    reason: str = "budget"


@dataclass(frozen=True)
class MemoryLoaded(AgentEvent):
    """Memory entries injected into one concrete model request.

    Entry identities, scopes and token accounting are content-free. Memory
    bodies stay inside the assembled prompt and are never copied into events.
    """

    entry_ids: Tuple[str, ...] = ()
    scope_counts: Tuple[Tuple[str, int], ...] = ()
    tokens: int = 0
    source: str = "scoped_memory"
    request_hash: str = ""
    principal_id: str = ""
    retrieval_ms: float = 0.0
    status: str = "ok"
    read_kind: str = "context_index"
    result_count: int = 0
    query_digest: str = ""
    query_chars: int = 0
    turn_id: str = ""
    step: int = 0
    session_id: str = ""
    run_id: str = ""
    task_id: str = ""
    agent_id: str = ""


@dataclass(frozen=True)
class KnowledgeLoaded(AgentEvent):
    """Content-free identities for knowledge evidence in one request."""

    document_ids: Tuple[str, ...] = ()
    chunk_ids: Tuple[str, ...] = ()
    sources: Tuple[str, ...] = ()
    scope_counts: Tuple[Tuple[str, int], ...] = ()
    tokens: int = 0
    query_digest: str = ""
    query_chars: int = 0
    retrieval_ms: float = 0.0
    status: str = "ok"


@dataclass(frozen=True)
class MemoryCandidateObserved(AgentEvent):
    """Auto Memory produced or refreshed one review candidate."""

    candidate_id: str
    status: str = "pending"
    trigger: str = ""
    confidence: float = 0.0
    conflict_count: int = 0
    digest: str = ""
    source: str = "auto-memory"
    turn_id: str = ""
    step: int = 0
    session_id: str = ""
    run_id: str = ""
    task_id: str = ""
    agent_id: str = ""


@dataclass(frozen=True)
class MemoryWritten(AgentEvent):
    """A memory mutation completed; no memory body is included."""

    memory_id: str = ""
    action: str = "added"
    scope: str = ""
    kind: str = ""
    tokens: int = 0
    source: str = "manual"
    candidate_id: str = ""
    previous_memory_id: str = ""
    reason: str = ""
    index_latency_ms: float = 0.0
    confidence: float = 0.0
    ttl_seconds: Optional[float] = None
    valid_to: str = ""
    expires_at: Optional[float] = None
    memory_type: str = ""
    origin: str = ""
    stability_layer: str = ""
    sensitivity: str = ""
    turn_id: str = ""
    step: int = 0
    session_id: str = ""
    run_id: str = ""
    task_id: str = ""
    agent_id: str = ""


@dataclass(frozen=True)
class MemoryGovernanceChanged(AgentEvent):
    """A correction, revocation or deletion changed memory availability.

    The event deliberately carries identities and bounded reasons only.  The
    authoritative memory body remains in the scoped memory store.
    """

    memory_id: str
    action: str
    scope: str = ""
    kind: str = ""
    previous_revision: int = 0
    revision: int = 0
    tombstone_ids: Tuple[str, ...] = ()
    affected_ids: Tuple[str, ...] = ()
    reason: str = ""
    policy_version: str = ""
    operator: str = ""
    index_latency_ms: float = 0.0
    source: str = "memory-governance"
    confidence: float = 0.0
    ttl_seconds: Optional[float] = None
    valid_to: str = ""
    expires_at: Optional[float] = None
    memory_type: str = ""
    origin: str = ""
    stability_layer: str = ""
    sensitivity: str = ""
    turn_id: str = ""
    step: int = 0
    session_id: str = ""
    run_id: str = ""
    task_id: str = ""
    agent_id: str = ""
    deletion_manifest: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class CompactCheckpointCreated(AgentEvent):
    """A pre-compact handoff checkpoint was persisted."""

    checkpoint_id: str
    generation: int = 0
    before_tokens: int = 0
    after_tokens: int = 0
    summary_digest: str = ""
    strategy: str = "structured_summary"
    trigger: str = "manual"
    source_savings: Tuple[Tuple[str, int], ...] = ()


@dataclass(frozen=True)
class ResourcePressureDecided(AgentEvent):
    """Unified resource pressure decision for one step (content-light)."""

    action: str = "stable"
    degradation_level: str = "normal"
    reason: str = ""
    snapshot: Mapping[str, object] = field(default_factory=dict)
    compaction_changed: bool = False
    headroom_restored: bool = False
    requires_user: bool = False
    stop: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

@dataclass(frozen=True)
class DecisionRecorded(AgentEvent):
    """Explicit, content-light decision fact for routing/governance/acceptance."""

    decision_id: str = ""
    kind: str = ""
    candidates: Tuple[str, ...] = ()
    chosen: str = ""
    reason: str = ""
    policy: str = ""
    evidence_digest: str = ""
    actor: str = ""
    turn_id: str = ""
    step: int = 0
    session_id: str = ""
    task_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)
    def __post_init__(self) -> None:
        object.__setattr__(self, "decision_id", str(self.decision_id or "").strip())
        object.__setattr__(self, "kind", str(self.kind or "").strip())
        object.__setattr__(self, "chosen", str(self.chosen or "").strip())
        object.__setattr__(self, "reason", str(self.reason or "")[:500])
        object.__setattr__(self, "policy", str(self.policy or "").strip())
        object.__setattr__(self, "evidence_digest", str(self.evidence_digest or "").strip())
        object.__setattr__(self, "actor", str(self.actor or "").strip())
        object.__setattr__(self, "candidates", tuple(dict.fromkeys(str(item) for item in self.candidates if str(item).strip())))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))


# Compatibility name used by early Step 89 integrations.
ToolsMicrocompacted = ContextMicrocompacted
