"""Deterministic commit snapshot and quality validation for compaction."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping, Protocol, Sequence

from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.tool import ToolContext
from krelcode.core.messages import Message
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import CompactionValidated
from .compact_summary import (
    CompactFile,
    CompactSummary,
    CompactTestStatus,
    merge_summaries,
)
from .compact_summary_audit import CompactionCoverage
from .context_plan import history_digest
from .working_context import WorkingContextSnapshot

_TEST_RE = re.compile(
    r"(?i)(?:^|[\s;&|])(?:pytest|py\.test|tox|nox|unittest|"
    r"npm\s+(?:run\s+)?test|cargo\s+test|go\s+test|make\s+test)"
)


@dataclass(frozen=True)
class CompactionCommitSnapshot:
    goal: str = ""
    acceptance_criteria: tuple[str, ...] = ()
    critical_constraints: tuple[str, ...] = ()
    decisions: tuple[str, ...] = ()
    confirmed_facts: tuple[str, ...] = ()
    open_issues: tuple[str, ...] = ()
    failed_attempts: tuple[str, ...] = ()
    files: tuple[CompactFile, ...] = ()
    tests: tuple[CompactTestStatus, ...] = ()
    artifacts: tuple[Mapping[str, object], ...] = ()
    plan: Mapping[str, object] = field(default_factory=dict)
    permission_mode: str = ""
    budget: Mapping[str, object] = field(default_factory=dict)
    source_refs: tuple[str, ...] = ()

    def to_compact_summary(self, *, compacted_messages: int) -> CompactSummary:
        handoff = []
        if self.permission_mode:
            handoff.append(f"permission_mode: {self.permission_mode}")
        if self.plan:
            handoff.append("plan_present: true")
        if self.artifacts:
            handoff.append(f"artifacts: {len(self.artifacts)}")
        if self.budget:
            handoff.append(_budget_handoff(self.budget))
        handoff.extend(f"fact: {fact}" for fact in self.confirmed_facts)
        return CompactSummary(
            goal=self.goal,
            decisions=self.decisions,
            files=self.files,
            tests=self.tests,
            errors=self.failed_attempts,
            open_issues=self.open_issues,
            next_steps=_plan_next_steps(self.plan),
            critical_constraints=(
                *self.critical_constraints,
                *self.acceptance_criteria,
            ),
            handoff_notes=tuple(handoff),
            source="working_context",
            compacted_messages=compacted_messages,
            coverage=CompactionCoverage(
                source_refs=self.source_refs),
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "goal": self.goal,
            "acceptance_criteria": list(self.acceptance_criteria),
            "critical_constraints": list(self.critical_constraints),
            "decisions": list(self.decisions),
            "confirmed_facts": list(self.confirmed_facts),
            "open_issues": list(self.open_issues),
            "failed_attempts": list(self.failed_attempts),
            "files": [item.as_dict() for item in self.files],
            "tests": [item.as_dict() for item in self.tests],
            "artifacts": [dict(item) for item in self.artifacts],
            "plan": dict(self.plan),
            "permission_mode": self.permission_mode,
            "budget": dict(self.budget),
            "source_refs": list(self.source_refs),
        }


@dataclass(frozen=True)
class CompactionQualityReport:
    passed: bool
    fact_retention_rate: float
    missing_facts: tuple[str, ...]
    contradiction_count: int
    contradiction_rate: float
    reference_availability_rate: float
    unavailable_references: tuple[str, ...]
    continuation_ready: bool
    continuation_checks: Mapping[str, bool]
    before_tokens: int
    after_tokens: int
    rehydration_tokens: int
    net_savings_tokens: int
    cost_benefit_ratio: float
    continue_success_rate: float | None = None
    continue_success_status: str = "pending_runtime_evaluation"

    def as_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "fact_retention_rate": self.fact_retention_rate,
            "missing_facts": list(self.missing_facts),
            "contradiction_count": self.contradiction_count,
            "contradiction_rate": self.contradiction_rate,
            "reference_availability_rate": (
                self.reference_availability_rate),
            "unavailable_references": list(self.unavailable_references),
            "continuation_ready": self.continuation_ready,
            "continuation_checks": dict(self.continuation_checks),
            "before_tokens": self.before_tokens,
            "after_tokens": self.after_tokens,
            "rehydration_tokens": self.rehydration_tokens,
            "net_savings_tokens": self.net_savings_tokens,
            "cost_benefit_ratio": self.cost_benefit_ratio,
            "continue_success_rate": self.continue_success_rate,
            "continue_success_status": self.continue_success_status,
        }


class _WorkingContextStorePort(Protocol):
    def snapshot(self) -> WorkingContextSnapshot: ...


class _BudgetSnapshotPort(Protocol):
    def as_record(self) -> Mapping[str, object]: ...


class _BudgetLedgerPort(Protocol):
    def snapshot(self) -> _BudgetSnapshotPort: ...


class CompactionCommitHostPort(Protocol):
    @property
    def application_request(self) -> ApplicationRequest | None: ...

    @property
    def agent_contract(self) -> AgentContract | None: ...

    @property
    def budget_ledger(self) -> _BudgetLedgerPort | None: ...

    @property
    def working_context_store(self) -> _WorkingContextStorePort: ...

    _turn_tool_context: ToolContext


class CompactionQualityHostPort(Protocol):
    last_compaction_quality: CompactionQualityReport | None

    async def _emit(self, event: AgentEvent) -> None: ...


def build_compaction_commit_snapshot(
    host: CompactionCommitHostPort,
) -> CompactionCommitSnapshot:
    application = host.application_request
    contract = host.agent_contract
    snapshot = host.working_context_store.snapshot()
    plan_control = host._turn_tool_context.plan_control
    plan = plan_control.as_dict() if plan_control is not None else {}
    budget = _budget_record(host.budget_ledger)
    critical = tuple(
        entry.content for entry in snapshot.entries
        if entry.kind == "critical_constraint"
    )
    decisions = tuple(
        entry.content for entry in snapshot.entries
        if entry.kind == "decision"
    )
    confirmed = tuple(
        entry.content for entry in snapshot.entries
        if entry.kind == "observation"
        and entry.status in {"active", "observed", "succeeded"}
    )
    issues = tuple(
        entry.content for entry in snapshot.entries
        if entry.kind in {"error", "open_issue", "verification_gap"}
    )
    failed = tuple(
        f"{entry.kind}:{entry.content}" for entry in snapshot.entries
        if entry.status in {"failed", "error", "blocked"}
    )
    files = tuple(
        CompactFile(
            path=str((entry.metadata or {}).get("path") or ""),
            status=(
                entry.status
                if entry.status in {"created", "modified", "read", "touched"}
                else "modified"
            ),
            note=entry.content[:300],
        )
        for entry in snapshot.entries
        if entry.kind == "file"
        and str((entry.metadata or {}).get("path") or "").strip()
    )
    tests = _tests_from_working_context(snapshot)
    artifacts = tuple(
        {
            "id": str(entry.metadata.get("artifact_id") or ""),
            "path": str(entry.metadata.get("path") or ""),
            "source": entry.source,
        }
        for entry in snapshot.entries
        if entry.metadata.get("artifact_id")
    )
    refs = _source_refs(snapshot)
    return CompactionCommitSnapshot(
        goal=(
            application.goal if application is not None
            else contract.goal if contract is not None else ""),
        acceptance_criteria=(
            application.acceptance.criteria
            if application is not None
            else contract.intent.acceptance.criteria
            if contract is not None else ()),
        critical_constraints=critical,
        decisions=decisions,
        confirmed_facts=confirmed,
        open_issues=issues,
        failed_attempts=failed,
        files=files,
        tests=tests,
        artifacts=artifacts,
        plan=plan,
        permission_mode=host._turn_tool_context.runtime.permission_mode.value,
        budget=budget,
        source_refs=refs,
    )


def evaluate_compaction_quality(
    *,
    commit: CompactionCommitSnapshot,
    summary: CompactSummary,
    middle: Sequence[Message],
    before_tokens: int,
    after_tokens: int,
    rehydration_tokens: int = 0,
    workspace_root: Path | None = None,
) -> CompactionQualityReport:
    required = _unique((
        *commit.acceptance_criteria,
        *commit.critical_constraints,
        *commit.decisions,
        *commit.confirmed_facts,
        *commit.open_issues,
        *commit.failed_attempts,
    ))
    summary_values = _unique((
        *summary.completed,
        *summary.decisions,
        *summary.errors,
        *summary.open_issues,
        *summary.next_steps,
        *summary.critical_constraints,
        *summary.handoff_notes,
    ))
    missing = tuple(
        fact for fact in required
        if not _fact_retained(fact, summary_values)
    )
    retention = (
        1.0 if not required else
        max(0.0, 1.0 - len(missing) / len(required))
    )
    expected_tests = {
        item.name: item.status for item in commit.tests
    }
    contradictions = sum(
        1 for item in summary.tests
        if item.name in expected_tests
        and expected_tests[item.name] != item.status
    )
    contradiction_rate = (
        contradictions / len(expected_tests) if expected_tests else 0.0
    )
    expected_refs = set(commit.source_refs).union(
        compact_source_refs(middle))
    summary_refs = set(summary.source_refs)
    unavailable = tuple(sorted(
        ref for ref in expected_refs
        if ref not in summary_refs
        or not _reference_available(ref, workspace_root)
    ))
    reference_rate = (
        1.0 if not expected_refs
        else 1.0 - len(unavailable) / len(expected_refs)
    )
    continuation_checks = {
        "goal": bool(summary.goal or commit.goal),
        "acceptance": bool(commit.acceptance_criteria),
        "plan_or_next_steps": bool(commit.plan or summary.next_steps),
        "permission_mode": bool(commit.permission_mode),
    }
    continuation_ready = all(continuation_checks.values())
    net_savings = max(0, before_tokens - after_tokens - rehydration_tokens)
    benefit_ratio = (
        net_savings / max(1, rehydration_tokens)
        if rehydration_tokens > 0 else float(net_savings > 0)
    )
    passed = (
        retention >= 0.9
        and contradictions == 0
        and reference_rate >= 0.8
        and continuation_ready
    )
    return CompactionQualityReport(
        passed=passed,
        fact_retention_rate=round(retention, 4),
        missing_facts=missing,
        contradiction_count=contradictions,
        contradiction_rate=round(contradiction_rate, 4),
        reference_availability_rate=round(reference_rate, 4),
        unavailable_references=unavailable,
        continuation_ready=continuation_ready,
        continuation_checks=continuation_checks,
        before_tokens=max(0, int(before_tokens)),
        after_tokens=max(0, int(after_tokens)),
        rehydration_tokens=max(0, int(rehydration_tokens)),
        net_savings_tokens=net_savings,
        cost_benefit_ratio=round(benefit_ratio, 4),
    )


async def complete_compaction_lifecycle(
    host: CompactionQualityHostPort,
    *,
    commit: CompactionCommitSnapshot,
    summary: CompactSummary,
    pre_compact_history: Sequence[Message],
    head_end: int,
    middle_end: int,
    before_tokens: int,
    after_tokens: int,
    rehydration_tokens: int = 0,
    workspace_root: Path | None = None,
) -> CompactionQualityReport:
    middle = tuple(pre_compact_history)[
        max(0, int(head_end)):max(0, int(middle_end))]
    report = evaluate_compaction_quality(
        commit=commit,
        summary=summary,
        middle=middle,
        before_tokens=before_tokens,
        after_tokens=after_tokens,
        rehydration_tokens=rehydration_tokens,
        workspace_root=workspace_root,
    )
    host.last_compaction_quality = report
    await host._emit(CompactionValidated({
        **report.as_dict(),
        "summary_digest": summary.digest,
        "summary_source": summary.source,
        "summary_generation": summary.generation,
        "coverage": summary.coverage_record,
    }))
    return report


def compact_source_refs(messages: Sequence[Message]) -> tuple[str, ...]:
    refs: list[str] = []
    for message in messages:
        for call in message.tool_calls or ():
            refs.append(f"tool-call:{call.id}:{call.name}")
            path = str(call.arguments.get("path") or "").strip()
            if path:
                refs.append(f"file:{path}")
        if message.role == "tool":
            call_id = message.tool_call_id or ""
            if call_id:
                refs.append(f"tool-result:{call_id}")
            meta = message.tool_meta or {}
            artifact_id = str(meta.get("artifact_id") or "").strip()
            if artifact_id:
                refs.append(f"artifact:{artifact_id}")
            path = str(meta.get("path") or "").strip()
            if path:
                refs.append(f"file:{path}")
    return _unique(refs)


def compact_coverage(
    messages: Sequence[Message],
) -> tuple[int, int, str]:
    non_summary = sum(
        1 for message in messages
        if not str(message.content or "").startswith("[上下文摘要]")
    )
    return non_summary, len(messages), history_digest(messages)


def merge_compaction_summaries(
    *,
    previous: CompactSummary | None,
    authoritative: CompactSummary | None,
    working: CompactSummary,
    history: CompactSummary,
    model: CompactSummary | None,
) -> CompactSummary:
    """Merge derived summaries, then let authoritative task facts win."""
    return merge_summaries(
        previous, working, history, model, authoritative)


def apply_compaction_coverage(
    summary: CompactSummary,
    *,
    middle: Sequence[Message],
    compacted_messages: int,
) -> CompactSummary:
    covered_count, _, coverage_digest = compact_coverage(middle)
    current = CompactionCoverage(
        start=max(0, compacted_messages - covered_count),
        end=compacted_messages,
        digest=coverage_digest,
        source_refs=tuple(dict.fromkeys(
            (*summary.source_refs, *compact_source_refs(middle)))),
    )
    return replace(summary, coverage=summary.coverage.merged(current))


def _budget_record(
    ledger: _BudgetLedgerPort | None,
) -> Mapping[str, object]:
    if ledger is None:
        return {}
    try:
        return dict(ledger.snapshot().as_record())
    except Exception:
        return {}


def _budget_handoff(budget: Mapping[str, object]) -> str:
    action = str(budget.get("action") or "unknown")
    dimensions = budget.get("dimensions")
    used = [
        f"{item.get('dimension')}={item.get('used')}"
        for item in (dimensions if isinstance(dimensions, list) else ())
        if isinstance(item, Mapping) and float(item.get("used") or 0) > 0
    ]
    return "budget: " + action + (f" ({', '.join(used)})" if used else "")


def _source_refs(snapshot: WorkingContextSnapshot) -> tuple[str, ...]:
    refs: list[str] = []
    for entry in snapshot.entries:
        refs.append(f"working:{entry.id}")
        if entry.source:
            refs.append(f"source:{entry.source}")
        for key in ("artifact_id", "checkpoint_id", "observation_id"):
            value = str((entry.metadata or {}).get(key) or "").strip()
            if value:
                refs.append(f"{key}:{value}")
        path = str((entry.metadata or {}).get("path") or "").strip()
        if path:
            refs.append(f"file:{path}")
    return _unique(refs)


def _tests_from_working_context(
    snapshot: WorkingContextSnapshot,
) -> tuple[CompactTestStatus, ...]:
    tests: list[CompactTestStatus] = []
    for entry in snapshot.entries:
        if entry.kind != "command" or not _TEST_RE.search(entry.content):
            continue
        tests.append(CompactTestStatus(
            name=entry.content[:200],
            status=(
                "passed" if entry.status == "succeeded"
                else "failed" if entry.status == "failed"
                else "unknown"),
            detail=entry.content[:300],
        ))
    return tuple(tests)


def _plan_next_steps(plan: Mapping[str, object]) -> tuple[str, ...]:
    nodes = plan.get("nodes")
    if not isinstance(nodes, (list, tuple)):
        return ()
    steps = []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        if str(node.get("status") or "") in {
            "pending", "waiting", "in_progress", "blocked", "failed",
        }:
            objective = str(node.get("objective") or "").strip()
            if objective:
                steps.append(objective)
    return tuple(steps[:12])


def _fact_retained(fact: str, summary_values: Sequence[str]) -> bool:
    normalized = _normalize(fact)
    if not normalized:
        return True
    return any(
        normalized in _normalize(value)
        or _normalize(value) in normalized
        for value in summary_values if _normalize(value)
    )


def _normalize(value: object) -> str:
    return " ".join(str(value or "").casefold().split())


def _unique(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        text for value in values
        if (text := str(value).strip())
    ))


def _reference_available(ref: str, workspace_root: Path | None) -> bool:
    if not ref.startswith("file:") or workspace_root is None:
        return True
    path = Path(ref.removeprefix("file:"))
    candidate = path if path.is_absolute() else workspace_root / path
    return candidate.exists()


__all__ = [
    "CompactionCommitHostPort",
    "CompactionCommitSnapshot",
    "CompactionQualityReport",
    "build_compaction_commit_snapshot",
    "complete_compaction_lifecycle",
    "compact_coverage",
    "compact_source_refs",
    "apply_compaction_coverage",
    "evaluate_compaction_quality",
    "merge_compaction_summaries",
]
