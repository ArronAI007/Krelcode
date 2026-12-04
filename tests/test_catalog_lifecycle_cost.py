"""Unified lifecycle planning, cost attribution and quality-gate tests."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from krelcode.contracts.catalog_lifecycle import (
    CatalogLifecyclePolicy,
    CatalogLifecycleRule,
)
from krelcode.contracts.cost_governance import (
    CostDimensions,
    CostRollupReport,
)
from krelcode.contracts.cost_quality import CostQualityMetrics, CostQualityPolicy
from krelcode.contracts.cost_quality_derivation import cost_quality_metrics_from_knowledge_ab, evaluate_cost_quality_acceptance
from krelcode.contracts.state_objects import (
    RebuildCostClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
)
from krelcode.contracts.storage_lifecycle import (
    StorageLifecycleAction,
    StorageLifecycleEvent,
    StorageLifecycleEventType,
    StorageObjectKind,
)
from krelcode.storage.storage_lifecycle import (
    LocalStorageLifecycleReaper,
    LocalStorageLifecycleRegistry,
)
from krelcode.agent.usage import UsageTracker
from krelcode.core.events import LLMResponseReceived
from krelcode.core.messages import Message
from krelcode.observability.cost_governance import LocalCostLedger
from krelcode.storage.catalog_lifecycle import (
    CatalogLifecyclePolicyResolver,
    LocalCatalogLifecyclePlanner,
)


def _manifest(
    object_id: str,
    kind: StateObjectKind,
    *,
    status: StateObjectStatus = StateObjectStatus.ACTIVE,
    rebuildable: bool = False,
    created_at: float = 1_000.0,
) -> StateObjectManifest:
    return StateObjectManifest(
        object_id=object_id,
        object_kind=kind,
        scope=StateScope.PROJECT,
        tenant_id="tenant-a",
        project_id="project-a",
        workspace_id="workspace-a",
        agent_id="agent-a",
        task_id="task-a",
        source_system="test-runtime",
        physical_backend="test",
        size_bytes=1_024,
        rebuildable=rebuildable,
        rebuild_cost_class=(
            RebuildCostClass.MODERATE
            if rebuildable else RebuildCostClass.NONE
        ),
        retention_rule_id=f"test:{kind.value}",
        status=status,
        created_at=created_at,
        updated_at=created_at,
    )


def test_manifest_lifecycle_fields_plan_rebuild_and_archive_safely() -> None:
    stale = _manifest(
        "derived-view",
        StateObjectKind.DERIVED_VIEW,
        status=StateObjectStatus.STALE,
        rebuildable=True,
    )
    plan = LocalCatalogLifecyclePlanner(object()).plan(
        manifests=(stale,),
        now=stale.created_at + 200_000,
    )

    decision = plan.decisions[0]
    assert plan.dry_run is True
    assert decision.action is StorageLifecycleAction.REBUILD
    assert decision.executor_id == "derived-view-lifecycle"
    assert decision.size_bytes == 1_024
    assert decision.rebuild_cost_class is RebuildCostClass.MODERATE
    assert decision.retention_rule_id == "test:derived_view"
    assert decision.estimated_cost_usd > 0
    assert stale.status is StateObjectStatus.STALE

    artifact = _manifest("artifact", StateObjectKind.ARTIFACT)
    delete_policy = CatalogLifecyclePolicy(rules=(
        CatalogLifecycleRule(
            rule_id="delete-artifacts",
            object_kinds=(StateObjectKind.ARTIFACT,),
            delete_after_seconds=100,
            allow_delete=True,
            executor_id="artifact-lifecycle",
        ),
    ))
    delete_decision = CatalogLifecyclePolicyResolver(
        delete_policy,
    ).resolve(artifact, now=artifact.created_at + 101)
    assert delete_decision.action is StorageLifecycleAction.DELETE

    protected = StateObjectManifest(
        object_id="legal",
        object_kind=StateObjectKind.EVIDENCE,
        scope=StateScope.PROJECT,
        physical_backend="test",
        status=StateObjectStatus.LEGAL_HOLD,
        retention="legal_hold",
        created_at=1_000.0,
        updated_at=1_000.0,
    )
    protected_decision = CatalogLifecyclePolicyResolver(
        delete_policy,
    ).resolve(protected, now=10**9)
    assert protected_decision.protected is True
    assert protected_decision.action is StorageLifecycleAction.KEEP_HOT


def test_memory_knowledge_graph_and_cache_keep_domain_executors() -> None:
    manifests = (
        _manifest("memory", StateObjectKind.MEMORY),
        _manifest(
            "chunk",
            StateObjectKind.KNOWLEDGE_CHUNK,
            rebuildable=True,
        ),
        _manifest(
            "relation",
            StateObjectKind.SEMANTIC_RELATION,
            rebuildable=True,
        ),
        _manifest(
            "derived",
            StateObjectKind.DERIVED_VIEW,
            rebuildable=True,
        ),
        _manifest(
            "cache",
            StateObjectKind.REPO_MAP_CACHE,
            rebuildable=True,
        ),
    )
    plan = LocalCatalogLifecyclePlanner(object()).plan(manifests=manifests)

    executors = {
        item.object_id: item.executor_id for item in plan.decisions
    }
    assert executors == {
        "memory": "memory-lifecycle",
        "chunk": "knowledge-lifecycle",
        "relation": "graph-lifecycle",
        "derived": "derived-view-lifecycle",
        "cache": "derived-view-lifecycle",
    }


def test_cost_ledger_rolls_up_storage_index_and_model_by_identity(
    tmp_path: Path,
) -> None:
    manifest = _manifest(
        "cache",
        StateObjectKind.REPO_MAP_CACHE,
        rebuildable=True,
    )
    dimensions = CostDimensions(
        tenant_id="tenant-a",
        project_id="project-a",
        workspace_id="workspace-a",
        agent_id="agent-a",
        task_id="task-a",
    )
    ledger = LocalCostLedger(
        tmp_path / "cost-ledger.jsonl",
        catalog=SimpleNamespace(get=lambda object_id: (
            manifest if object_id == manifest.object_id else None
        )),
    )
    ledger.record_storage_event(
        StorageLifecycleEvent(
            event_type=StorageLifecycleEventType.ARCHIVED,
            object_kind=StorageObjectKind.CACHE,
            object_id=manifest.object_id,
            tenant_id="tenant-a",
            size_bytes=1_000,
            cost=0.2,
        ),
        manifest=manifest,
    )
    ledger.record_index_cost(
        object_id=manifest.object_id,
        source_bytes=1_000,
        rebuilt_bytes=2_500,
        rebuilt_items=10,
        amount_usd=0.3,
        manifest=manifest,
    )
    ledger.record_model_usage(
        tokens=1_500,
        amount_usd=0.5,
        dimensions=dimensions,
    )
    ledger.record_model_usage(
        tokens=100,
        amount_usd=0.1,
        dimensions=CostDimensions(
            tenant_id="tenant-b",
            project_id="project-b",
        ),
    )

    report = ledger.rollup(group_by=(
        "tenant_id",
        "project_id",
        "workspace_id",
        "agent_id",
        "task_id",
    ))

    assert isinstance(report, CostRollupReport)
    assert len(report.aggregates) == 2
    primary = next(
        item for item in report.aggregates
        if item.dimensions.tenant_id == "tenant-a"
    )
    assert primary.storage_cost_usd == 0.2
    assert primary.index_cost_usd == 0.3
    assert primary.model_cost_usd == 0.5
    assert primary.total_cost_usd == 1.0
    assert primary.bytes == 2_000
    assert primary.index_source_bytes == 1_000
    assert primary.rebuild_bytes == 2_500
    assert primary.rebuild_amplification == 2.5
    reloaded = LocalCostLedger(tmp_path / "cost-ledger.jsonl")
    assert reloaded.rollup().total_cost_usd == report.total_cost_usd


def test_cost_quality_gate_joins_quality_and_resource_thresholds() -> None:
    knowledge_report = SimpleNamespace(
        knowledge_success_rate=0.95,
        knowledge_edited_file_recall=0.92,
        knowledge_incorrect_edit_rate=0.02,
        knowledge_average_tokens=20_000,
        knowledge_p95_latency_ms=8_000,
        knowledge_p99_latency_ms=12_000,
    )
    metrics = cost_quality_metrics_from_knowledge_ab(
        knowledge_report,
        average_cost_usd=0.4,
        rebuild_amplification=1.2,
    )
    passed = evaluate_cost_quality_acceptance(
        metrics,
        CostQualityPolicy(
            maximum_average_cost_usd=0.5,
            maximum_rebuild_amplification=1.5,
        ),
    )
    assert passed.passed is True

    failed = evaluate_cost_quality_acceptance(
        CostQualityMetrics(
            task_pass_rate=0.8,
            correct_file_recall=0.8,
            incorrect_edit_rate=0.2,
            average_tokens=200_000,
            p95_latency_ms=20_000,
            p99_latency_ms=30_000,
            average_cost_usd=2.0,
            rebuild_amplification=3.0,
        ),
        CostQualityPolicy(maximum_average_cost_usd=1.0),
    )
    assert failed.passed is False
    assert {
        "task-pass-rate",
        "correct-file-recall",
        "incorrect-edit-rate",
        "average-tokens",
        "average-cost",
        "rebuild-amplification",
    }.issubset(failed.violations)


def test_usage_tracker_records_model_cost_with_runtime_dimensions(
    tmp_path: Path,
) -> None:
    dimensions = CostDimensions(
        tenant_id="tenant-a",
        project_id="project-a",
        workspace_id="workspace-a",
        agent_id="agent-a",
        task_id="task-a",
        task_type="bug_fix",
    )
    ledger = LocalCostLedger(tmp_path / "cost-ledger.jsonl")
    tracker = UsageTracker(
        cost_ledger=ledger,
        dimensions_provider=lambda: dimensions,
    )
    tracker.on_event(LLMResponseReceived(
        message=Message.assistant("ok"),
        usage={
            "input_tokens": 80,
            "output_tokens": 20,
            "total_tokens": 100,
        },
    ))

    report = ledger.rollup()
    assert report.tokens == 100
    assert report.aggregates[0].dimensions.task_type == "bug_fix"


def test_storage_reaper_records_cost_without_metrics_subscriber(
    tmp_path: Path,
) -> None:
    ledger = LocalCostLedger(tmp_path / "cost-ledger.jsonl")
    reaper = LocalStorageLifecycleReaper(
        LocalStorageLifecycleRegistry(tmp_path / "lifecycle.sqlite3"),
        cost_ledger=ledger,
    )
    reaper.record_workspace_archived(SimpleNamespace(
        workspace_id="workspace-a",
        tenant_id="tenant-a",
        owner_principal_id="alice",
        project_id="project-a",
        session_id="session-a",
        created_at=1_000.0,
        updated_at=2_000.0,
    ))

    report = ledger.rollup()
    assert report.aggregates[0].event_count == 1
    assert report.aggregates[0].storage_cost_usd >= 0
