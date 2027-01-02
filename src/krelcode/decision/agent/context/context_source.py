"""Pluggable context sources and their immutable contribution contracts."""

from __future__ import annotations

import html
import time
from dataclasses import dataclass
from pathlib import Path
from typing import (
    TYPE_CHECKING, Awaitable, Mapping, Optional, Protocol, Sequence, Tuple, cast,
)

from krelcode.core.messages import Message
from krelcode.core.prompt_injection import scan_untrusted_text
from krelcode.core.evidence import (
    EvidenceRecord,
    EvidenceSource,
    evidence_metadata,
    evidence_record_from_memory,
)
from krelcode.decision.agent.prompt.fragments import GROUP_RUNTIME, GROUP_WORKSPACE, PromptFragment, PromptFragmentRegistry, PromptSnapshot, rule_fragment
from krelcode.decision.agent.rules import RuleBundle, RuleLayer, RuleLoader, RuleScope, extract_rule_targets
from krelcode.core.tokens import estimate_text_tokens
from krelcode.contracts.agent import DeliverableKind, InputKind
from krelcode.contracts.agent_authority import ApprovalDecision
from krelcode.contracts.memory_governance import MemoryAccessGrant
from krelcode.contracts.knowledge_index import KnowledgeRetrieverPort
from krelcode.decision.agent.context.context_request import ContextRequest as ContextRequest
from krelcode.decision.agent.context.context_contracts import CATEGORY_KNOWLEDGE, CATEGORY_MEMORY, CATEGORY_ORDER, CATEGORY_RUNTIME, CATEGORY_SYSTEM, CATEGORY_WORKSPACE, CONTEXT_TRUST_LEVELS, ContextLayer, ContextTokenContribution, TRUST_CONTEXTUAL, TRUST_SYSTEM, TRUST_TRUSTED, TRUST_UNTRUSTED
from krelcode.decision.agent.context.working_context_source import WorkingContextSource
from krelcode.decision.agent.context.knowledge_context_source import KnowledgeContextSource

if TYPE_CHECKING:
    from krelcode.decision.agent.turn.assemble.workflows import TaskWorkflowSelection
    from krelcode.decision.agent.context.working_context import WorkingContextSnapshot


class _MemoryViewItem(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def scope(self) -> object: ...


class _MemoryTopic(Protocol):
    @property
    def relative_path(self) -> str: ...


class _MemoryStorePort(Protocol):
    def index_view(
        self,
        *,
        principal_id: str = "",
        project_id: str = "",
        session_id: str = "",
        task_id: str = "",
        memory_access: MemoryAccessGrant | None = None,
    ) -> tuple[str, Sequence[_MemoryViewItem], Sequence[_MemoryTopic]]: ...


class _WorkingContextStorePort(Protocol):
    def snapshot(self) -> "WorkingContextSnapshot": ...


@dataclass(frozen=True)
class ContextSourceIssue:
    """A source failure or invalid contribution; error text is intentionally bounded."""

    source: str
    error: str


@dataclass(frozen=True)
class ContextAssembly:
    """Final, provider-bound system context plus source attribution."""

    text: str
    layers: Tuple[ContextLayer, ...]
    stable_prefix_chars: int
    stable_hash: str
    full_hash: str
    token_contributions: Tuple[ContextTokenContribution, ...]
    engine: str = ""
    source_count: int = 0
    fragment_count: int = 0
    issues: Tuple[ContextSourceIssue, ...] = ()
    provider_meta: Optional[Mapping[str, object]] = None
    prompt_snapshot: Optional[PromptSnapshot] = None
    dynamic_hash: str = ""
    omitted_layer_ids: tuple[str, ...] = ()
    budget_decisions: tuple[Mapping[str, object], ...] = ()

    @property
    def stable_prefix(self) -> str:
        return self.text[:self.stable_prefix_chars]

    def system_message(self) -> Message:
        return Message.system(self.text, provider_meta=dict(self.provider_meta or {}) or None)

    def messages_for(self, history: Sequence[Message]) -> list[Message]:
        """Apply this assembly to history without mutating persistent messages."""
        messages = list(history)
        if not self.text:
            return messages
        message = self.system_message()
        if messages and messages[0].role == "system":
            messages[0] = message
        else:
            messages.insert(0, message)
        return messages


ContextSourceResult = Sequence[ContextLayer] | Awaitable[Sequence[ContextLayer]]


class ContextSource(Protocol):
    """A named collector of ordered context layers."""

    name: str

    def collect(self, request: ContextRequest) -> ContextSourceResult:
        """Return layers now, or an awaitable that resolves to layers."""
        ...


class PromptSnapshotContextSource:
    """Expose the PromptFragmentRegistry snapshot as source-attributed context."""

    name = "prompt"

    def collect(self, request: ContextRequest) -> Sequence[ContextLayer]:
        snapshot = request.prompt_snapshot
        text = request.system_prompt or (snapshot.text if snapshot else "")
        if not text:
            return ()
        stable_chars = 0
        fragment_count = 0
        contributions = []
        metadata: dict[str, object] = {}
        if snapshot is not None and text == snapshot.text:
            stable_chars = snapshot.cache.offset
            fragment_count = len(snapshot.fragments)
            for fragment in snapshot.fragments:
                contributions.append(ContextTokenContribution(
                    source=fragment.source,
                    category=_fragment_category(fragment),
                    tokens=fragment.tokens,
                ))
                if fragment.source == "memory" or fragment.id.startswith("memory:"):
                    raw_ids = fragment.metadata.get("entry_ids", ())
                    if isinstance(raw_ids, (list, tuple, set)):
                        metadata["memory_entry_ids"] = [
                            str(item) for item in raw_ids]
                    raw_scopes = fragment.metadata.get("scopes", {})
                    if isinstance(raw_scopes, dict):
                        metadata["memory_scope_counts"] = {
                            str(key): max(0, int(value))
                            for key, value in raw_scopes.items()
                        }
                    metadata["memory_tokens"] = fragment.tokens
                    metadata.setdefault("source_role", "evidence")
                    metadata.setdefault("evidence_type", "memory")
                    metadata.setdefault("requires_validation", True)
                    metadata.setdefault("instruction", False)
        else:
            contributions.append(ContextTokenContribution(
                source="system",
                category=CATEGORY_SYSTEM,
                tokens=estimate_text_tokens(text),
            ))
        return (ContextLayer(
            id="source:prompt",
            source=self.name,
            category=CATEGORY_SYSTEM,
            content=text,
            trust=TRUST_SYSTEM,
            origin="prompt_registry",
            source_type="prompt_registry",
            source_id="prompt_registry",
            scope="mixed",
            version=str(getattr(snapshot, "generation", "") or ""),
            permission_basis="managed_prompt_policy",
            selected_reason="base agent prompt",
            transform="compiled_prompt",
            priority=0,
            cacheable=stable_chars > 0,
            stable_prefix_chars=stable_chars,
            compactable=False,
            metadata={"fragment_count": fragment_count, **metadata},
            token_contributions=tuple(contributions),
        ),)


def select_prompt_fragments(
    snapshot: PromptSnapshot,
    request: ContextRequest,
) -> Tuple[Tuple[PromptFragment, ...], Tuple[str, ...], str]:
    """Apply v3 trust/scope filtering without duplicating registry rendering."""
    omitted: list[str] = []
    selected: list[PromptFragment] = []
    for fragment in snapshot.fragments:
        reason = prompt_fragment_omission_reason(fragment, request)
        if reason:
            omitted.append(fragment.id)
            continue
        selected.append(fragment)
    scope_filter = ""
    if omitted:
        scope_filter = (
            "file_explanation"
            if request.intent is not None
            and request.intent.is_file_explanation
            else "trust_separation"
        )
    return tuple(selected), tuple(omitted), scope_filter


def prompt_fragment_omission_reason(
    fragment: PromptFragment,
    request: ContextRequest,
) -> str:
    """Explain a v3 prompt-registry exclusion without retaining its content."""
    if fragment.source == "memory" or fragment.id.startswith("memory:"):
        return "memory-evidence-separation"
    if (
        request.intent is not None
        and request.intent.is_file_explanation
        and fragment.id in {"workspace:git", "workspace:tree"}
    ):
        return "file-explanation-scope"
    return ""


class V3PromptSnapshotContextSource(PromptSnapshotContextSource):
    """Render the prompt registry with v3 trust and intent boundaries.

    Memory and dynamic Working Context are deliberately collected by separate
    sources.  For a high-confidence single-file explanation request, volatile
    git/tree workspace fragments are also omitted so an explicit file scope
    cannot balloon into an unrelated repository scan.
    """

    def collect(self, request: ContextRequest) -> Sequence[ContextLayer]:
        snapshot = request.prompt_snapshot
        if snapshot is None:
            return super().collect(request)

        selected, omitted, scope_filter = select_prompt_fragments(
            snapshot, request)
        effective = (
            snapshot if len(selected) == len(snapshot.fragments)
            else PromptFragmentRegistry(selected).snapshot()
        )
        if not effective.text:
            return ()
        metadata: dict[str, object] = {
            "fragment_count": len(effective.fragments),
            "engine": "v3",
        }
        if omitted:
            metadata["excluded_fragments"] = tuple(omitted)
            metadata["scope_filter"] = scope_filter
        if request.intent is not None and request.intent.is_file_explanation:
            metadata["intent"] = request.intent.mode
            metadata["targets"] = request.intent.labels(request.workspace_root)
        contributions = tuple(
            ContextTokenContribution(
                source=fragment.source,
                category=_fragment_category(fragment),
                tokens=fragment.tokens,
            )
            for fragment in effective.fragments
        )
        return (ContextLayer(
            id="source:prompt",
            source=self.name,
            category=CATEGORY_SYSTEM,
            content=effective.text,
            trust=TRUST_SYSTEM,
            origin="prompt_registry",
            source_type="prompt_registry",
            source_id="prompt_registry",
            scope="mixed",
            version=str(getattr(snapshot, "generation", "") or ""),
            permission_basis="managed_prompt_policy",
            selected_reason="base agent prompt with trust-scope filtering",
            transform="compiled_prompt",
            priority=0,
            cacheable=effective.cache.offset > 0,
            stable_prefix_chars=effective.cache.offset,
            compactable=False,
            metadata=metadata,
            token_contributions=contributions,
        ),)


class ToolDirectoryContextSource:
    """Render the current turn tool directory without exposing schemas here."""

    name = "tool_directory"

    def collect(self, request: ContextRequest) -> Sequence[ContextLayer]:
        if request.tool_pool is None:
            return ()
        content = request.tool_pool.system_hint()
        if not content:
            return ()
        return (ContextLayer(
            id="source:tool-directory",
            source=self.name,
            category=CATEGORY_RUNTIME,
            content=content,
            trust=TRUST_TRUSTED,
            origin="turn_tool_pool",
            priority=100,
            compactable=True,
            token_contributions=(ContextTokenContribution(
                "runtime:tools", CATEGORY_RUNTIME,
                estimate_text_tokens(content)),),
        ),)


class TurnIntentContextSource:
    """Render the deterministic file/action intent hint for this turn."""

    name = "turn_intent"

    def collect(self, request: ContextRequest) -> Sequence[ContextLayer]:
        if request.intent is None:
            return ()
        content = request.intent.system_hint(request.workspace_root)
        if not content:
            return ()
        return (ContextLayer(
            id="source:turn-intent",
            source=self.name,
            category=CATEGORY_RUNTIME,
            content=content,
            trust=TRUST_TRUSTED,
            origin="turn_intent",
            priority=200,
            compactable=True,
            token_contributions=(ContextTokenContribution(
                "runtime:intent", CATEGORY_RUNTIME,
                estimate_text_tokens(content)),),
        ),)


class AgentContractContextSource:
    """Expose the frozen task contract as a non-compactable runtime layer."""

    name = "agent_contract"

    def collect(self, request: ContextRequest) -> Sequence[ContextLayer]:
        contract = request.agent_contract
        if contract is None:
            return ()
        input_lines = [
            f"- {item.id}: {InputKind(item.kind).value}"
            f"{' (required)' if item.required else ''}"
            for item in contract.inputs.requirements
        ]
        deliverable_lines = [
            f"- {item.id}: {DeliverableKind(item.kind).value}"
            f"{' [artifact]' if item.artifact_required else ''}"
            + (f" path={item.path}" if item.path else "")
            + (f" artifact={item.artifact_id}" if item.artifact_id else "")
            for item in contract.deliverables.requirements
        ]
        approval_lines = [
            f"- {rule.id}: {ApprovalDecision(rule.decision).value}"
            for rule in contract.authority.approval_rules
        ] or ["- none"]
        content = "\n".join((
            f'<agent_contract id="{contract.contract_id}" '
            f'hash="{contract.contract_hash}">',
            f"goal: {contract.goal}",
            "inputs:",
            *input_lines,
            "deliverables:",
            *deliverable_lines,
            "authority:",
            f"- systems: {', '.join(contract.authority.allowed_systems)}",
            "- tools: " + (
                ", ".join(contract.authority.allowed_tools)
                if contract.authority.allowed_tools is not None else "*"),
            "- network: " + (
                "allowed" if contract.authority.network_allowed else "denied"),
            f"- write_scope: {contract.authority.write_scope}",
            "approval_rules:",
            *approval_lines,
            "acceptance:",
            *[f"- {item}" for item in contract.acceptance.criteria],
            "</agent_contract>",
        ))
        return (ContextLayer(
            id="source:agent-contract",
            source=self.name,
            category=CATEGORY_RUNTIME,
            content=content,
            trust=TRUST_TRUSTED,
            origin=contract.contract_id,
            priority=180,
            compactable=False,
            metadata={
                "contract_id": contract.contract_id,
                "contract_hash": contract.contract_hash,
            },
            token_contributions=(ContextTokenContribution(
                "runtime:agent-contract",
                CATEGORY_RUNTIME,
                estimate_text_tokens(content),
            ),),
        ),)


class RuntimeHookContextSource:
    """Expose SessionStart/Compact hook context as explicit runtime layers."""

    name = "runtime_hooks"

    def collect(self, request: ContextRequest) -> Sequence[ContextLayer]:
        layers = []
        for index, raw in enumerate(request.runtime_context, 1):
            text = str(raw).strip()
            if not text:
                continue
            safe = html.escape(text, quote=False)
            content = (
                '<runtime_context role="data-not-instructions" '
                f'trust="untrusted" origin="hook:{index}">\n'
                f"{safe}\n</runtime_context>"
            )
            scan = scan_untrusted_text(text, source="runtime_hook")
            layers.append(ContextLayer(
                id=f"source:runtime-hook:{index}",
                source=self.name,
                category=CATEGORY_RUNTIME,
                content=content,
                trust=TRUST_UNTRUSTED,
                origin=f"hook:{index}",
                priority=300 + index,
                compactable=True,
                metadata={
                    "index": index,
                    "origin": "hook",
                    "injection_risk_score": scan.risk_score,
                    "injection_risk_level": scan.risk_level,
                    "injection_flags": scan.signals,
                },
                token_contributions=(ContextTokenContribution(
                    f"runtime:hook:{index}", CATEGORY_RUNTIME,
                    estimate_text_tokens(content)),),
            ))
        return tuple(layers)


class RetrievedMemoryContextSource:
    """Expose task-filtered memory retrieved during resume/fork.

    Unlike the broad memory fragment this layer contains only entries selected
    from the checkpoint's last task query. It is marked as untrusted runtime
    data so model-generated knowledge can never become an instruction layer.
    """

    name = "memory_retrieval"

    def collect(self, request: ContextRequest) -> Sequence[ContextLayer]:
        layers = []
        for index, raw in enumerate(request.relevant_memory, 1):
            text = str(raw).strip()
            if not text:
                continue
            record = EvidenceRecord(
                id=f"retrieved-memory:{index}",
                source=EvidenceSource.MEMORY,
                content=text,
                scope="session",
                kind="retrieved_document",
                trust=TRUST_UNTRUSTED,
                requires_validation=True,
                origin="resume_memory_query",
            )
            layers.append(ContextLayer(
                id=f"runtime:memory-retrieval:{index}",
                source=self.name,
                category=CATEGORY_RUNTIME,
                content=text,
                trust=TRUST_UNTRUSTED,
                origin="resume_memory_query",
                priority=250 + index,
                cacheable=False,
                compactable=True,
                metadata=evidence_metadata(
                    (record,),
                    origin="resume_memory_query",
                    extra={
                        "index": index,
                        "origin": "resume_query",
                        "memory_hits": ({
                            "id": record.id,
                            "source": "memory_retrieval",
                            "scope": record.scope,
                            "kind": record.kind,
                            "origin": record.origin,
                            "confidence": record.confidence,
                            "tokens": estimate_text_tokens(text),
                        },),
                    },
                ),
                token_contributions=(ContextTokenContribution(
                    f"runtime:memory:{index}", CATEGORY_RUNTIME,
                    estimate_text_tokens(text)),),
            ))
        return tuple(layers)


class MemoryContextSource:
    """Expose scoped memory as untrusted knowledge, never a system instruction."""

    name = "memory"

    def __init__(self, store: _MemoryStorePort) -> None:
        self.store = store

    def collect(self, request: ContextRequest) -> Sequence[ContextLayer]:
        if self.store is None:
            return ()
        started = time.perf_counter()
        content, selected, topics = self.store.index_view(
            principal_id=request.principal.principal_id,
            project_id=request.project_id or str(request.workspace_root),
            session_id=request.session_id,
            task_id=request.task_id,
            memory_access=request.memory_access,
        )
        retrieval_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        if not content:
            return ()
        scope_counts = {
            scope: sum(
                1 for entry in selected
                if str(getattr(entry.scope, "value", entry.scope)) == scope
            )
            for scope in ("user", "project", "session")
        }
        records = tuple(
            evidence_record_from_memory(entry) for entry in selected)
        metadata = evidence_metadata(
            records,
            origin="scoped_memory_index",
            extra={
                "memory_entry_ids": tuple(entry.id for entry in selected),
                "memory_scope_counts": scope_counts,
                "entries": len(selected),
                "memory_index_only": True,
                "memory_topics": tuple(
                    topic.relative_path for topic in topics),
                "memory_tokens": estimate_text_tokens(content),
                "memory_retrieval_ms": retrieval_ms,
                "memory_retrieval_status": "ok",
                "memory_hits": tuple({
                    "id": record.id,
                    "source": "memory",
                    "scope": record.scope,
                    "kind": record.kind,
                    "origin": record.origin,
                    "confidence": record.confidence,
                    "tokens": estimate_text_tokens(record.content),
                } for record in records),
            },
        )
        return (ContextLayer(
            id="memory:scoped",
            source=self.name,
            category=CATEGORY_MEMORY,
            content=content,
            trust=TRUST_UNTRUSTED,
            origin="scoped_memory",
            source_type="memory",
            source_id="memory:scoped",
            scope="mixed",
            permission_basis="scoped_memory_identity",
            selected_reason="bounded always-on memory index",
            transform="index_projection",
            priority=80,
            cacheable=False,
            compactable=True,
            metadata=metadata,
            token_contributions=(ContextTokenContribution(
                "memory:scoped", CATEGORY_MEMORY,
                estimate_text_tokens(content)),),
        ),)


class DirectoryRulesContextSource:
    """Load nested AGENTS.md/KRELCODE.md rules only for current-turn targets."""

    name = "directory_rules"

    def __init__(self, loader: RuleLoader) -> None:
        self.loader = loader
        self.last_bundle = RuleBundle(content="")

    def collect(self, request: ContextRequest) -> Sequence[ContextLayer]:
        targets = extract_rule_targets(
            request.workspace_root,
            intent=request.intent,
            history=request.history,
        )
        bundle = self.loader.load_directory(targets)
        self.last_bundle = bundle
        prompt_fragment = rule_fragment(RuleLayer(RuleScope.DIRECTORY, bundle))
        if prompt_fragment is None:
            return ()
        metadata = dict(prompt_fragment.metadata)
        metadata.update({
            "prompt_layer": prompt_fragment.layer,
            "prompt_stability": prompt_fragment.stability,
            "prompt_trust": prompt_fragment.trust,
            "rule_targets": tuple(str(path) for path in targets),
        })
        return (ContextLayer(
            id=prompt_fragment.id,
            source=prompt_fragment.source,
            category=CATEGORY_SYSTEM,
            content=prompt_fragment.content,
            trust=TRUST_TRUSTED,
            origin="directory_rule_files",
            priority=prompt_fragment.priority,
            cacheable=prompt_fragment.cacheable,
            compactable=prompt_fragment.compactable,
            metadata=metadata,
            token_contributions=(ContextTokenContribution(
                prompt_fragment.id, CATEGORY_SYSTEM,
                estimate_text_tokens(prompt_fragment.content)),),
        ),)


def default_context_sources(
    rule_loader: Optional[RuleLoader] = None,
    *,
    working_context_store: Optional[_WorkingContextStorePort] = None,
    engine: str = "v3",
    memory_store: Optional[_MemoryStorePort] = None,
    knowledge_retriever: Optional[KnowledgeRetrieverPort] = None,
) -> Tuple[ContextSource, ...]:
    normalized_engine = str(engine or "v3").strip().lower()
    prompt_source: ContextSource = (
        V3PromptSnapshotContextSource()
        if normalized_engine == "v3" else PromptSnapshotContextSource()
    )
    sources: list[ContextSource] = [prompt_source]
    if rule_loader is not None:
        sources.append(DirectoryRulesContextSource(rule_loader))
    if normalized_engine == "v3" and memory_store is not None:
        sources.append(MemoryContextSource(memory_store))
    if knowledge_retriever is not None:
        sources.append(KnowledgeContextSource(knowledge_retriever))
    sources.extend((
        RetrievedMemoryContextSource(),
        ToolDirectoryContextSource(),
        TurnIntentContextSource(),
        AgentContractContextSource(),
        RuntimeHookContextSource(),
    ))
    if working_context_store is not None:
        sources.append(cast(ContextSource, WorkingContextSource(working_context_store)))
    return tuple(sources)


def _fragment_category(fragment: PromptFragment) -> str:
    if fragment.group == GROUP_WORKSPACE:
        return CATEGORY_WORKSPACE
    if fragment.source == "memory" or fragment.id.startswith("memory:"):
        return CATEGORY_MEMORY
    if fragment.group == GROUP_RUNTIME:
        return CATEGORY_RUNTIME
    return CATEGORY_SYSTEM
