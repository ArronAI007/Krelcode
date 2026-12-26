"""Join authoritative Gateway correlations with Runtime task observations."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence

from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.task_observability import (
    TaskRuntimeMetrics,
    TaskRuntimeObservation,
)


_WAITING_STATUSES = frozenset({
    RuntimeTaskStatus.WAITING,
    RuntimeTaskStatus.WAITING_STORAGE,
})


def build_task_runtime_metrics(
    observations: Sequence[TaskRuntimeObservation],
    *,
    now: float | None = None,
    long_waiting_seconds: float = 300.0,
) -> TaskRuntimeMetrics:
    observed_now = time.time() if now is None else float(now)
    latest: dict[str, TaskRuntimeObservation] = {}
    for observation in observations:
        runtime_execution_id = (
            observation.correlation.execution_id
            or observation.state.runtime_execution_id
            or observation.state.task_id
            or observation.correlation.task_id
        )
        previous = latest.get(runtime_execution_id)
        if (
            previous is None
            or observation.observed_at >= previous.observed_at
        ):
            latest[runtime_execution_id] = observation

    active = queued = waiting = paused = retrying = 0
    completed = failed = active_leases = expired_leases = 0
    recovering = with_retries = total_attempts = 0
    waiting_transitions = retry_transitions = 0
    loop_events = tool_calls = run_starts = 0
    long_waiting = 0
    wait_seconds_total = 0.0
    for observation in latest.values():
        state = observation.state
        status = RuntimeTaskStatus(state.status)
        if status in {
            RuntimeTaskStatus.RUNNING,
            RuntimeTaskStatus.RETRYING,
        }:
            active += 1
        if status is RuntimeTaskStatus.QUEUED:
            queued += 1
        if status in _WAITING_STATUSES:
            waiting += 1
            waited = max(0.0, observed_now - (
                state.waiting_since or state.updated_at))
            wait_seconds_total += waited
            if waited >= max(0.0, float(long_waiting_seconds)):
                long_waiting += 1
        if status is RuntimeTaskStatus.PAUSED:
            paused += 1
        if status is RuntimeTaskStatus.RETRYING:
            retrying += 1
        if status is RuntimeTaskStatus.COMPLETED:
            completed += 1
        if status in {
            RuntimeTaskStatus.FAILED,
            RuntimeTaskStatus.TIMED_OUT,
            RuntimeTaskStatus.CANCELLED,
        }:
            failed += 1
        if state.recovery_decision is not None:
            recovering += 1
        total_attempts += max(0, int(state.attempts))
        if state.attempts > 1:
            with_retries += 1
        if state.lease is not None and not status.terminal:
            if state.lease.expires_at <= observed_now:
                expired_leases += 1
            else:
                active_leases += 1
        for event in observation.events:
            kind = str(event.get("event_type") or "").lower()
            payload = event.get("payload")
            payload = payload if isinstance(payload, Mapping) else {}
            to_status = str(
                payload.get("to_status")
                or payload.get("state")
                or "",
            ).lower()
            if kind == "task_state_transition":
                if to_status in {"waiting", "waiting_storage"}:
                    waiting_transitions += 1
                if to_status == "retrying":
                    retry_transitions += 1
            if kind in {"loopphasechanged", "loop_phase_changed"}:
                loop_events += 1
            if kind in {"toolcallstarted", "tool_call_started"}:
                tool_calls += 1
            if kind in {"runstarted", "run_started"}:
                run_starts += 1

    return TaskRuntimeMetrics(
        tasks_linked=len(latest),
        active_tasks=active,
        queued_tasks=queued,
        waiting_tasks=waiting,
        paused_tasks=paused,
        retrying_tasks=retrying,
        completed_tasks=completed,
        failed_tasks=failed,
        active_leases=active_leases,
        expired_leases=expired_leases,
        recovering_tasks=recovering,
        tasks_with_retries=with_retries,
        total_attempts=total_attempts,
        waiting_transitions=waiting_transitions,
        retry_transitions=retry_transitions,
        loop_phase_events=loop_events,
        tool_calls_started=tool_calls,
        run_starts=run_starts,
        long_waiting_tasks=long_waiting,
        current_wait_seconds_total=round(wait_seconds_total, 3),
        metadata={
            "join_key": "task_id",
            "trace_fallback_used": False,
            "waiting_states": sorted(
                item.value for item in _WAITING_STATUSES),
            "long_waiting_threshold_seconds": max(
                0.0, float(long_waiting_seconds)),
            "loop_metric": "LoopPhaseChanged event count",
            "active_lease_definition": (
                "nonterminal task with unexpired runtime lease"),
            "scope": "gateway_correlated_runtime_tasks",
        },
    )


__all__ = ["build_task_runtime_metrics"]
