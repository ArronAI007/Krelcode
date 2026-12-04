"""Derivations over ``catalog_lifecycle`` contracts."""

from __future__ import annotations

from krelcode.contracts.state_objects import StateObjectKind
from .catalog_lifecycle import CatalogLifecyclePolicy, CatalogLifecycleRule

__all__ = [
    "default_catalog_lifecycle_policy",
]

def default_catalog_lifecycle_policy() -> CatalogLifecyclePolicy:
    return CatalogLifecyclePolicy(rules=(
        CatalogLifecycleRule(
            rule_id="active-task-state",
            object_kinds=(
                StateObjectKind.TASK_STATE,
                StateObjectKind.EXECUTION,
                StateObjectKind.CHECKPOINT,
                StateObjectKind.SNAPSHOT,
            ),
            warm_after_seconds=24 * 60 * 60,
            cold_after_seconds=7 * 24 * 60 * 60,
            executor_id="task-state-lifecycle",
            priority=20,
        ),
        CatalogLifecycleRule(
            rule_id="memory-retention",
            object_kinds=(StateObjectKind.MEMORY,),
            warm_after_seconds=30 * 24 * 60 * 60,
            cold_after_seconds=180 * 24 * 60 * 60,
            executor_id="memory-lifecycle",
            priority=30,
        ),
        CatalogLifecycleRule(
            rule_id="knowledge-source-retention",
            object_kinds=(StateObjectKind.KNOWLEDGE_DOCUMENT,),
            warm_after_seconds=30 * 24 * 60 * 60,
            cold_after_seconds=180 * 24 * 60 * 60,
            executor_id="knowledge-lifecycle",
            priority=30,
        ),
        CatalogLifecycleRule(
            rule_id="knowledge-derived-retention",
            object_kinds=(
                StateObjectKind.KNOWLEDGE_CHUNK,
                StateObjectKind.CONTEXT_SUMMARY,
            ),
            warm_after_seconds=7 * 24 * 60 * 60,
            cold_after_seconds=30 * 24 * 60 * 60,
            executor_id="knowledge-lifecycle",
            priority=30,
        ),
        CatalogLifecycleRule(
            rule_id="graph-derived-retention",
            object_kinds=(
                StateObjectKind.SEMANTIC_ENTITY,
                StateObjectKind.SEMANTIC_RELATION,
            ),
            warm_after_seconds=7 * 24 * 60 * 60,
            cold_after_seconds=30 * 24 * 60 * 60,
            executor_id="graph-lifecycle",
            priority=30,
        ),
        CatalogLifecycleRule(
            rule_id="cache-and-view-retention",
            object_kinds=(
                StateObjectKind.REPO_MAP_CACHE,
                StateObjectKind.DERIVED_VIEW,
            ),
            warm_after_seconds=60 * 60,
            cold_after_seconds=24 * 60 * 60,
            executor_id="derived-view-lifecycle",
            priority=30,
        ),
        CatalogLifecycleRule(
            rule_id="artifact-evidence-retention",
            object_kinds=(
                StateObjectKind.ARTIFACT,
                StateObjectKind.EVIDENCE,
                StateObjectKind.WORKSPACE,
                StateObjectKind.EVENT_LOG,
            ),
            warm_after_seconds=7 * 24 * 60 * 60,
            cold_after_seconds=30 * 24 * 60 * 60,
            executor_id="artifact-lifecycle",
            priority=20,
        ),
    ))
