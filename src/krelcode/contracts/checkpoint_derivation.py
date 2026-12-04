"""Derivations over ``checkpoint`` contracts."""

from __future__ import annotations

from .checkpoint import CheckpointMetricsSummary, CheckpointPolicy, IncrementalCheckpointDecision

__all__ = [
    "decide_incremental_checkpoint",
]

def decide_incremental_checkpoint(
    summary: CheckpointMetricsSummary,
    policy: CheckpointPolicy,
) -> IncrementalCheckpointDecision:
    if summary.sample_count < policy.incremental_min_samples:
        return IncrementalCheckpointDecision(
            False,
            "insufficient checkpoint metrics",
            summary.sample_count,
            summary.average_size_bytes,
            summary.average_write_duration_ms,
            summary.average_restore_duration_ms,
        )
    size_pressure = (
        summary.average_size_bytes
        >= policy.incremental_size_threshold_bytes
    )
    write_pressure = (
        summary.average_write_duration_ms
        >= policy.incremental_write_threshold_ms
    )
    restore_pressure = (
        summary.average_restore_duration_ms
        >= policy.incremental_restore_threshold_ms
    )
    enabled = size_pressure and (write_pressure or restore_pressure)
    return IncrementalCheckpointDecision(
        enabled,
        (
            "checkpoint size and latency exceed incremental thresholds"
            if enabled
            else "full checkpoint remains within measured thresholds"
        ),
        summary.sample_count,
        summary.average_size_bytes,
        summary.average_write_duration_ms,
        summary.average_restore_duration_ms,
    )
