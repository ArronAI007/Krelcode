"""Aggregate wait, approval and live-resource HITL metrics."""

from __future__ import annotations

import time
from typing import Mapping, Sequence

from ...contracts.approval_case import (
    ApprovalCase,
    ApprovalCaseStatus,
)
from ...contracts.hitl_metrics import HITLMetricsSnapshot
from ...contracts.waiting import (
    WaitExecutionStrategy,
    WaitRecord,
    WaitRecordStatus,
)


def build_hitl_metrics(
    *,
    wait_records: Sequence[WaitRecord],
    approval_cases: Sequence[ApprovalCase] = (),
    failure_counts: Mapping[str, int] | None = None,
    live_processes: int = 0,
    live_environments: int = 0,
    live_connections: int = 0,
    live_background_tasks: int = 0,
    workflow_total_seconds: float | None = None,
    now: float | None = None,
) -> HITLMetricsSnapshot:
    current = time.time() if now is None else float(now)
    failures = dict(failure_counts or {})
    waits = tuple(wait_records)
    pending = [
        item for item in waits
        if WaitRecordStatus(item.status) is WaitRecordStatus.PENDING
    ]
    resolved = [
        item for item in waits
        if WaitRecordStatus(item.status) in {
            WaitRecordStatus.RESOLVED,
            WaitRecordStatus.EXPIRED,
            WaitRecordStatus.CANCELLED,
        }
    ]
    latencies = [
        max(0.0, _finished_at(item, current) - item.created_at) * 1000.0
        for item in resolved
    ]
    retained_seconds = sum(
        _wait_duration(item, current)
        for item in waits
        if WaitExecutionStrategy(item.strategy)
        is WaitExecutionStrategy.RUNNING
    )
    suspended = [
        item for item in waits
        if WaitExecutionStrategy(item.strategy)
        is not WaitExecutionStrategy.RUNNING
    ]
    release_ratio = (
        len(suspended) / len(waits) if waits else 0.0
    )
    approval_cases = tuple(approval_cases)
    approval_latencies = [
        max(0.0, _finished_at(item, current) - item.created_at) * 1000.0
        for item in resolved
        if item.kind == "approval"
    ]
    if not approval_latencies:
        approval_latencies = [
            max(0.0, float(item.resolved_at) - item.created_at) * 1000.0
            for item in approval_cases
            if item.resolved_at is not None
        ]
    approval_failures = sum(
        1 for item in approval_cases
        if ApprovalCaseStatus(item.status)
        is ApprovalCaseStatus.REAPPROVAL_REQUIRED
    )
    total_wait_seconds = sum(
        _wait_duration(item, current) for item in waits
    )
    suspend_failures = int(failures.get("suspend", 0))
    restore_failures = int(failures.get("restore", 0))
    resume_failures = int(failures.get("resume", 0))
    approval_resume_failures = (
        int(failures.get("approval_resume", 0))
        + approval_failures
    )
    wait_denominator = max(1, len(waits))
    approval_denominator = max(1, len(approval_cases))
    wait_ratio = (
        min(1.0, total_wait_seconds / float(workflow_total_seconds))
        if workflow_total_seconds is not None
        and workflow_total_seconds > 0 else 0.0
    )
    return HITLMetricsSnapshot(
        pending_waits=len(pending),
        resolved_waits=len(resolved),
        wait_latency_p50_ms=_percentile(latencies, 0.50),
        wait_latency_p95_ms=_percentile(latencies, 0.95),
        wait_latency_p99_ms=_percentile(latencies, 0.99),
        approval_latency_p50_ms=_percentile(
            approval_latencies, 0.50),
        approval_latency_p95_ms=_percentile(
            approval_latencies, 0.95),
        approval_latency_p99_ms=_percentile(
            approval_latencies, 0.99),
        environment_retained_seconds=round(retained_seconds, 6),
        environment_released_ratio=round(release_ratio, 6),
        suspend_failures=suspend_failures,
        suspend_failure_rate=suspend_failures / wait_denominator,
        restore_failures=restore_failures,
        restore_failure_rate=restore_failures / wait_denominator,
        resume_failures=resume_failures,
        resume_failure_rate=resume_failures / wait_denominator,
        approval_resume_failures=approval_resume_failures,
        approval_resume_failure_rate=(
            approval_resume_failures / approval_denominator),
        workflow_wait_ratio=round(wait_ratio, 6),
        live_processes=live_processes,
        live_environments=live_environments,
        live_connections=live_connections,
        live_background_tasks=live_background_tasks,
        metadata={
            "workflow_wait_ratio_basis": (
                "provided" if workflow_total_seconds is not None
                else "unavailable"),
            "environment_release_basis": (
                "wait strategy; backend release outcome is not inferred"),
            "failure_counter_scope": "runtime_process",
            "wait_record_count": len(waits),
        },
    )


def _finished_at(record: WaitRecord, now: float) -> float:
    return (
        float(record.resolved_at)
        if record.resolved_at is not None else now
    )


def _wait_duration(record: WaitRecord, now: float) -> float:
    return max(0.0, _finished_at(record, now) - record.created_at)


def _percentile(values: Sequence[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(
        len(ordered) - 1,
        max(0, int(round((len(ordered) - 1) * ratio))),
    )
    return round(ordered[index], 3)


__all__ = ["build_hitl_metrics"]
