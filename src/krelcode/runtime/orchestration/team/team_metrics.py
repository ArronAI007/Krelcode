"""Low-cardinality Team metrics derived from durable collaboration state."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Mapping

from ....contracts.observability_metrics import (
    DEFAULT_LATENCY_BUCKETS_MS,
    MetricObservation,
)
from ....contracts.team import (
    TeamMessageDeliveryStatus,
    TeamMessageKind,
    TeamState,
    TeamStatus,
    TeamTopology,
    TeamReviewDecision,
    TeamWorkItemStatus,
    WorkItemBlockerStatus,
    WorkItemRunReason,
    WorkItemRunStatus,
)


def _elapsed_ms(started_at: float, ended_at: float) -> float:
    return max(0.0, (ended_at - started_at) * 1_000.0)


def _text(value: object) -> str:
    return str(value or "").strip()


def _float(value: object) -> float:
    try:
        return max(0.0, float(str(value or 0.0)))
    except (TypeError, ValueError):
        return 0.0


@dataclass(frozen=True)
class TeamMetricsReport:
    observations: tuple[MetricObservation, ...]
    generated_at: float

    def to_dict(self) -> dict[str, object]:
        return {
            "generated_at": self.generated_at,
            "observations": [
                item.to_dict() for item in self.observations
            ],
        }


def build_team_metrics(
    state: TeamState,
    *,
    now: float | None = None,
) -> TeamMetricsReport:
    """Project team state without using WorkItem, Run or Trace IDs as labels."""
    current = time.time() if now is None else float(now)
    topology = TeamTopology(state.manifest.topology).value
    members = {
        member.agent_id: member for member in state.manifest.members}
    observations: list[MetricObservation] = []

    def histogram(
        name: str,
        value: float,
        labels: Mapping[str, str],
    ) -> None:
        observations.append(MetricObservation(
            name=name,
            value=max(0.0, value),
            labels=labels,
            buckets=DEFAULT_LATENCY_BUCKETS_MS,
        ))

    for item in state.work_items:
        member = members.get(item.owner_member_id)
        assignment_labels = {
            "agent_id": item.owner_member_id,
            "agent_template": (
                _text(member.definition) if member is not None else ""),
            "agent_version": (
                _text(member.metadata.get("agent_version"))
                if member is not None else ""),
            "topology": topology,
            "role": item.role,
        }
        if item.runs:
            histogram(
                "krelcode.team.work_item.queue.duration",
                _elapsed_ms(item.created_at, item.runs[0].started_at),
                {
                    "topology": topology,
                    "role": item.role,
                    "outcome": TeamWorkItemStatus(item.status).value,
                },
            )
        for run in item.runs:
            run_member = members.get(run.executor_member_id)
            run_labels = {
                **assignment_labels,
                "agent_id": run.executor_member_id,
                "agent_template": (
                    _text(run_member.definition)
                    if run_member is not None else ""),
                "agent_version": (
                    _text(run_member.metadata.get("agent_version"))
                    if run_member is not None else ""),
                "outcome": WorkItemRunStatus(run.status).value,
                "reason": WorkItemRunReason(run.reason).value,
                "usage_known": str(run.usage_known).lower(),
            }
            if run.ended_at > run.started_at:
                histogram(
                    "krelcode.team.work_item.duration",
                    _elapsed_ms(run.started_at, run.ended_at),
                    {
                        key: run_labels[key]
                        for key in (
                            "agent_id", "agent_template", "agent_version",
                            "topology", "role", "outcome",
                        )
                    },
                )
            if run.reason is WorkItemRunReason.REASSIGNMENT:
                observations.append(MetricObservation(
                    "krelcode.team.work_item.reassignments",
                    1.0,
                    labels=run_labels,
                ))
            if run.reason is WorkItemRunReason.REWORK:
                observations.append(MetricObservation(
                    "krelcode.team.work_item.rework",
                    1.0,
                    labels=run_labels,
                ))
            if run.cost_usd > 0.0:
                observations.append(MetricObservation(
                    "krelcode.team.known_cost",
                    run.cost_usd,
                    labels={
                        "team_id": state.manifest.team_id,
                        "agent_id": run.executor_member_id,
                        "agent_template": run_labels["agent_template"],
                        "agent_version": run_labels["agent_version"],
                        "topology": topology,
                        "usage_known": str(run.usage_known).lower(),
                    },
                ))
        if item.runs and item.status in {
            TeamWorkItemStatus.COMPLETED,
            TeamWorkItemStatus.FAILED,
            TeamWorkItemStatus.CANCELLED,
        }:
            first_run = item.runs[0]
            first_member = members.get(first_run.executor_member_id)
            observations.append(MetricObservation(
                "krelcode.team.work_item.first_run_outcome",
                1.0,
                labels={
                    **assignment_labels,
                    "agent_id": first_run.executor_member_id,
                    "agent_template": (
                        _text(first_member.definition)
                        if first_member is not None else ""),
                    "agent_version": (
                        _text(first_member.metadata.get("agent_version"))
                        if first_member is not None else ""),
                    "outcome": WorkItemRunStatus(first_run.status).value,
                },
            ))
        for blocker in item.blockers:
            ended_at = (
                blocker.resolved_at
                if blocker.resolved_at > 0.0 else current)
            histogram(
                "krelcode.team.blocker.duration",
                _elapsed_ms(blocker.created_at, ended_at),
                {
                    "kind": _text(blocker.kind),
                    "topology": topology,
                    "outcome": (
                        "resolved"
                        if blocker.status is WorkItemBlockerStatus.RESOLVED
                        else "open"),
                },
            )
        for review in item.reviews:
            histogram(
                "krelcode.team.review.wait",
                _elapsed_ms(item.created_at, review.created_at),
                {
                    **assignment_labels,
                    "role": review.role_id or item.role,
                    "outcome": TeamReviewDecision(review.decision).value,
                },
            )

    accepted_at = state.accepted_at
    if (
        accepted_at > 0.0
        or state.status is TeamStatus.READY_FOR_ACCEPTANCE
    ):
        completed_times = tuple(
            run.ended_at
            for item in state.work_items
            for run in item.runs
            if run.status is WorkItemRunStatus.COMPLETED
            and run.ended_at > 0.0
        )
        if completed_times:
            start = max(completed_times)
            end = accepted_at if accepted_at > 0.0 else current
            histogram(
                "krelcode.team.acceptance.wait",
                _elapsed_ms(start, end),
                {
                    "kind": "acceptance",
                    "topology": topology,
                    "outcome": (
                        "accepted"
                        if accepted_at > 0.0 else "ready"),
                },
            )

    for message in state.messages:
        if message.kind is not TeamMessageKind.HANDOFF:
            continue
        if message.delivery_status is TeamMessageDeliveryStatus.DELIVERED:
            end = message.delivered_at or message.acknowledged_at
            outcome = "delivered"
        elif message.delivery_status is TeamMessageDeliveryStatus.DEAD_LETTER:
            end = message.retry_at or message.created_at
            outcome = "dead_letter"
        else:
            end = current
            outcome = "pending"
        histogram(
            "krelcode.team.handoff.duration",
            _elapsed_ms(message.created_at, end),
            {
                "kind": "handoff",
                "topology": topology,
                "outcome": outcome,
            },
        )
    join_started = _float(
        state.manifest.metadata.get("subteam_join_started_at"))
    joined_at = _float(
        state.manifest.metadata.get("subteam_joined_at"))
    if join_started > 0.0:
        histogram(
            "krelcode.team.subteam.join_wait",
            _elapsed_ms(join_started, joined_at or current),
            {
                "kind": "subteam_join",
                "topology": topology,
                "outcome": "joined" if joined_at > 0.0 else "pending",
            },
        )
    return TeamMetricsReport(
        observations=tuple(observations),
        generated_at=current,
    )


__all__ = ["TeamMetricsReport", "build_team_metrics"]
