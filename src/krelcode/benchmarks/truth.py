"""Reconcile user preference, business result and environment evidence."""

from __future__ import annotations

from typing import Sequence

from ..contracts.evaluation_control import (
    ResolvedTruth,
    TruthClaim,
    TruthSource,
)
from ..contracts.outcome import BusinessOutcome, OutcomeStatus


_AUTHORITY: dict[TruthSource, float] = {
    TruthSource.ENVIRONMENT_EVIDENCE: 1.0,
    TruthSource.BUSINESS_RESULT: 0.95,
    TruthSource.HUMAN_REVIEW: 0.90,
    TruthSource.OPERATIONAL_CONVENIENCE: 0.60,
    TruthSource.USER_PREFERENCE: 0.40,
}


class TruthReconciler:
    def resolve(
        self,
        claims: Sequence[TruthClaim],
    ) -> ResolvedTruth:
        values = tuple(claims)
        if not values:
            return ResolvedTruth(
                subject_id="",
                authoritative_success=False,
                conflict=False,
                claims=(),
                reason="no truth evidence",
            )
        subject_ids = {item.subject_id for item in values}
        if len(subject_ids) != 1:
            raise ValueError("TruthClaim subject_id 不一致")
        outcomes = {item.success for item in values}
        ranked = sorted(
            values,
            key=lambda item: (
                _AUTHORITY[TruthSource(item.source)] * item.confidence,
                item.observed_at,
            ),
            reverse=True,
        )
        winner = ranked[0]
        return ResolvedTruth(
            subject_id=winner.subject_id,
            authoritative_success=winner.success,
            conflict=len(outcomes) > 1,
            claims=values,
            reason=(
                "environment evidence wins"
                if TruthSource(winner.source)
                is TruthSource.ENVIRONMENT_EVIDENCE
                else f"highest authority source: "
                     f"{TruthSource(winner.source).value}"
            ),
        )

    def from_outcome(
        self,
        outcome: BusinessOutcome,
        *,
        environment_success: bool | None = None,
        operational_success: bool | None = None,
    ) -> ResolvedTruth:
        subject = outcome.trace_id or outcome.task_id
        claims: list[TruthClaim] = [TruthClaim(
            source=TruthSource.BUSINESS_RESULT,
            subject_id=subject,
            success=outcome.status is OutcomeStatus.SUCCESS,
            confidence=0.95,
            evidence_refs=tuple(outcome.artifact_ids),
            metadata={"outcome_id": outcome.outcome_id},
        )]
        if outcome.user_feedback is not None:
            claims.append(TruthClaim(
                source=TruthSource.USER_PREFERENCE,
                subject_id=subject,
                success=outcome.user_feedback.accepted,
                confidence=(
                    outcome.user_feedback.rating / 5.0
                    if outcome.user_feedback.rating else 0.7
                ),
                actor=outcome.user_feedback.actor,
                metadata={
                    "rating": outcome.user_feedback.rating,
                    "comment": outcome.user_feedback.comment,
                },
            ))
        if environment_success is not None:
            claims.append(TruthClaim(
                source=TruthSource.ENVIRONMENT_EVIDENCE,
                subject_id=subject,
                success=environment_success,
                confidence=1.0,
            ))
        if operational_success is not None:
            claims.append(TruthClaim(
                source=TruthSource.OPERATIONAL_CONVENIENCE,
                subject_id=subject,
                success=operational_success,
                confidence=0.8,
            ))
        return self.resolve(claims)


__all__ = ["TruthReconciler"]
