"""Governed release lifecycle, canary state and target confirmation."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import replace
from typing import Mapping, Sequence

from ..contracts.change_admission import (
    AdmissionDecision,
    AdmissionStatus,
    ChangeCandidate,
)
from krelcode.contracts.evaluation_control import EvaluationRunManifest
from krelcode.contracts.evaluation_release import ReleaseRecommendation, ReleaseStatus, RolloutStage
from ..contracts.release_components import (
    ReleaseComponent,
    ReleaseComponentRequirement,
    ReleaseCompatibilityReport,
)
from krelcode.contracts.release_components_derivation import evaluate_release_compatibility, release_components_from_manifest
from ..contracts.release_candidate import (
    ReleaseCandidateRecord,
    ReleaseCandidateStatus,
)
from ..contracts.release_lifecycle import (
    CanaryControlAction,
    CanaryControlDecision,
    ReleaseBatch,
    ReleaseBatchStatus,
    ReleaseCanaryPolicy,
    ReleaseControlStorePort,
    ReleaseLifecycleError,
    ReleaseRollbackPlan,
    ReleaseRoutingDecision,
    ReleaseStateTransition,
    ReleaseTargetAcknowledgement,
    ReleaseTargetStatus,
    canary_bucket,
)
from krelcode.contracts.release_lifecycle_derivation import evaluate_canary_control, transition_release_batch
from ..contracts.runtime_release import RuntimeReleaseManifest
from ..contracts.release_rollback import ReleasePropagationSummary


class ReleaseControlPlane:
    """Persist release state without mutating runtime traffic directly."""

    def __init__(
        self,
        store: ReleaseControlStorePort,
        *,
        clock: object | None = None,
    ) -> None:
        self.store = store
        self._clock = clock

    def register_candidate(
        self,
        candidate: ChangeCandidate,
        *,
        admission: AdmissionDecision,
        recommendation: ReleaseRecommendation | None,
        runtime_release: RuntimeReleaseManifest,
        evaluation_manifest: EvaluationRunManifest | None = None,
        dependencies: Mapping[
            str, Sequence[ReleaseComponentRequirement]
        ] | None = None,
        components: Sequence[ReleaseComponent] | None = None,
        rollback_target_batch_id: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> ReleaseCandidateRecord:
        if admission.candidate_id != candidate.candidate_id:
            raise ReleaseLifecycleError(
                "AdmissionDecision 与 ChangeCandidate 不匹配")
        if (
            recommendation is not None
            and recommendation.candidate_id != candidate.candidate_id
        ):
            raise ReleaseLifecycleError(
                "ReleaseRecommendation 与 ChangeCandidate 不匹配")
        resolved_components = (
            tuple(components)
            if components is not None
            else release_components_from_manifest(
                runtime_release, dependencies=dependencies)
        )
        compatibility = evaluate_release_compatibility(resolved_components)
        compatibility_issues = list(compatibility.issues)
        if evaluation_manifest is not None:
            if (
                evaluation_manifest.harness_release_hash
                and evaluation_manifest.harness_release_hash
                != runtime_release.release_hash
            ):
                compatibility_issues.append(
                    "evaluation-runtime-release-mismatch")
            runtime_prompt_hash = str(
                runtime_release.prompt_release.get(
                    "release_hash") or "")
            if (
                evaluation_manifest.prompt_release_hash
                and runtime_prompt_hash
                and evaluation_manifest.prompt_release_hash
                != runtime_prompt_hash
            ):
                compatibility_issues.append(
                    "evaluation-prompt-release-mismatch")
        if compatibility_issues:
            compatibility = ReleaseCompatibilityReport(
                False,
                tuple(dict.fromkeys(compatibility_issues)),
                build_order=compatibility.build_order,
                rollback_order=compatibility.rollback_order,
            )
        recommendation_status = (
            ReleaseStatus(recommendation.status).value
            if recommendation is not None else "")
        rejected = (
            admission.status is not AdmissionStatus.ADMITTED
            or (
                recommendation is not None
                and ReleaseStatus(recommendation.status)
                is ReleaseStatus.REJECT
            )
            or not compatibility.passed
        )
        status = (
            ReleaseCandidateStatus.REJECTED
            if rejected else ReleaseCandidateStatus.ADMITTED
        )
        existing = self.store.get_candidate(candidate.candidate_id)
        if existing is not None:
            if (
                existing.candidate_hash == candidate.candidate_hash
                and existing.runtime_release_hash
                == runtime_release.release_hash
                and existing.admission_release_id
                == admission.release_id
                and existing.evaluation_manifest_hash
                == (
                    evaluation_manifest.manifest_hash
                    if evaluation_manifest is not None else "")
            ):
                return existing
            raise ReleaseLifecycleError(
                "同一 Release candidate_id 已绑定其他内容")
        resolved_metadata = dict(metadata or {})
        if recommendation is not None:
            resolved_metadata["release_recommendation"] = (
                recommendation.to_dict())
            if recommendation.rollout_plan is not None:
                resolved_metadata["canary_policy"] = (
                    _canary_policy(recommendation).to_dict())
        record = ReleaseCandidateRecord(
            candidate_id=candidate.candidate_id,
            candidate_hash=candidate.candidate_hash,
            change_type=candidate.change_type.value,
            target=candidate.target,
            risk=candidate.risk.value,
            status=status,
            admission_status=admission.status.value,
            admission_release_id=admission.release_id,
            recommendation_status=recommendation_status,
            evaluation_manifest_hash=(
                evaluation_manifest.manifest_hash
                if evaluation_manifest is not None else ""),
            runtime_release_id=runtime_release.release_id,
            runtime_release_hash=runtime_release.release_hash,
            components=resolved_components,
            compatibility=compatibility,
            rollback_target_batch_id=rollback_target_batch_id,
            created_at=self._now(),
            metadata=resolved_metadata,
        )
        self.store.save_candidate(record)
        return record

    def create_batch(
        self,
        candidate_id: str,
        *,
        actor: str,
        previous_batch_id: str = "",
        rollback_target_batch_id: str = "",
        recommendation: ReleaseRecommendation | None = None,
        metadata: Mapping[str, object] | None = None,
    ) -> ReleaseBatch:
        candidate = self.store.get_candidate(candidate_id)
        if candidate is None:
            raise ReleaseLifecycleError(
                f"未知 Release candidate: {candidate_id}")
        if candidate.status is not ReleaseCandidateStatus.ADMITTED:
            raise ReleaseLifecycleError(
                "Release candidate 未准入，不能创建发布批次")
        batch_id = "release-batch-" + _digest({
            "candidate": candidate.candidate_id,
            "candidate_hash": candidate.candidate_hash,
            "runtime_release": candidate.runtime_release_hash,
        })[:20]
        existing = self.store.get_batch(batch_id)
        if existing is not None:
            return existing
        raw_policy = candidate.metadata.get("canary_policy")
        policy = (
            _canary_policy(recommendation)
            if recommendation is not None
            else ReleaseCanaryPolicy.from_mapping(
                raw_policy if isinstance(raw_policy, Mapping) else {})
        )
        now = self._now()
        proposed = ReleaseBatch(
            batch_id=batch_id,
            candidate_id=candidate.candidate_id,
            candidate_hash=candidate.candidate_hash,
            status=ReleaseBatchStatus.PROPOSED,
            runtime_release_id=candidate.runtime_release_id,
            runtime_release_hash=candidate.runtime_release_hash,
            admission_release_id=candidate.admission_release_id,
            evaluation_manifest_hash=candidate.evaluation_manifest_hash,
            canary_policy=policy,
            compatibility=candidate.compatibility,
            components=candidate.components,
            rollback_target_batch_id=(
                rollback_target_batch_id
                or candidate.rollback_target_batch_id),
            previous_batch_id=previous_batch_id,
            created_at=now,
            updated_at=now,
            metadata=metadata or {},
        )
        self.store.save_batch(proposed)
        admitted, transition = transition_release_batch(
            proposed,
            ReleaseBatchStatus.ADMITTED,
            actor=actor,
            reason="release candidate admitted",
            now=now,
        )
        self.store.save_batch(
            admitted,
            transition=transition,
            expected_updated_at=proposed.updated_at,
        )
        approved, transition = transition_release_batch(
            admitted,
            ReleaseBatchStatus.APPROVED,
            actor=actor,
            reason="release batch constructed locally; activation remains explicit",
            now=now,
        )
        self.store.save_batch(
            approved,
            transition=transition,
            expected_updated_at=admitted.updated_at,
        )
        return approved

    def start_canary(
        self,
        batch_id: str,
        *,
        actor: str,
        policy: ReleaseCanaryPolicy | None = None,
        reason: str = "",
    ) -> ReleaseBatch:
        batch = self._batch(batch_id)
        current = batch
        if current.status is ReleaseBatchStatus.ADMITTED:
            current, transition = transition_release_batch(
                current,
                ReleaseBatchStatus.APPROVED,
                actor=actor,
                reason="canary requested",
                now=self._now(),
            )
            self.store.save_batch(
                current,
                transition=transition,
                expected_updated_at=batch.updated_at,
            )
        if current.status is not ReleaseBatchStatus.APPROVED:
            raise ReleaseLifecycleError(
                "当前 Release 状态不能启动 Canary: "
                f"{ReleaseBatchStatus(current.status).value}")
        if policy is not None:
            current = replace(current, canary_policy=policy)
        updated, transition = transition_release_batch(
            current,
            ReleaseBatchStatus.CANARY,
            actor=actor,
            reason=reason or "canary started",
            traffic_percentage=current.canary_policy.traffic_percentage,
            evidence={"canary_policy": current.canary_policy.to_dict()},
            now=self._now(),
        )
        self.store.save_batch(
            updated,
            transition=transition,
            expected_updated_at=current.updated_at,
        )
        return updated

    def observe_canary(
        self,
        batch_id: str,
        *,
        actor: str,
        total: int,
        success_rate: float,
        error_rate: float,
        p95_latency_ms: float,
    ) -> tuple[ReleaseBatch, CanaryControlDecision]:
        batch = self._batch(batch_id)
        if batch.status is not ReleaseBatchStatus.CANARY:
            raise ReleaseLifecycleError(
                "当前 Release 状态不是 Canary: "
                f"{ReleaseBatchStatus(batch.status).value}")
        decision = evaluate_canary_control(
            batch.canary_policy,
            stage=batch.stage,
            total=total,
            success_rate=success_rate,
            error_rate=error_rate,
            p95_latency_ms=p95_latency_ms,
        )
        if CanaryControlAction(decision.action) is CanaryControlAction.HOLD:
            return batch, decision
        if (
            CanaryControlAction(decision.action)
            is CanaryControlAction.ROLLBACK
        ):
            updated, transition = transition_release_batch(
                batch,
                ReleaseBatchStatus.ROLLED_BACK,
                actor=actor,
                reason=decision.reason,
                evidence=decision.to_dict(),
                now=self._now(),
            )
            self.store.save_batch(
                updated,
                transition=transition,
                expected_updated_at=batch.updated_at,
            )
            return updated, decision
        next_stage = (
            RolloutStage(decision.next_stage)
            if decision.next_stage is not None
            else RolloutStage(batch.stage)
        )
        if next_stage is RolloutStage.FULL:
            updated, transition = transition_release_batch(
                batch,
                ReleaseBatchStatus.ACTIVE,
                actor=actor,
                reason=decision.reason,
                evidence=decision.to_dict(),
                now=self._now(),
            )
            self.store.save_batch(
                updated,
                transition=transition,
                expected_updated_at=batch.updated_at,
            )
            return updated, decision
        updated = replace(
            batch,
            stage=next_stage,
            traffic_percentage=decision.traffic_percentage,
            reason=decision.reason,
            updated_at=self._now(),
        )
        transition = ReleaseStateTransition(
            transition_id="release-transition-" + _digest({
                "batch": batch.batch_id,
                "from_stage": RolloutStage(batch.stage).value,
                "to_stage": next_stage.value,
                "at": updated.updated_at,
            })[:16],
            batch_id=batch.batch_id,
            from_status=batch.status,
            to_status=updated.status,
            from_stage=batch.stage,
            to_stage=next_stage,
            actor=actor,
            reason=decision.reason,
            evidence=decision.to_dict(),
            at=updated.updated_at,
        )
        self.store.save_batch(
            updated,
            transition=transition,
            expected_updated_at=batch.updated_at,
        )
        return updated, decision

    def activate(
        self,
        batch_id: str,
        *,
        actor: str,
        reason: str = "",
    ) -> ReleaseBatch:
        batch = self._batch(batch_id)
        updated, transition = transition_release_batch(
            batch,
            ReleaseBatchStatus.ACTIVE,
            actor=actor,
            reason=reason or "release activated",
            now=self._now(),
        )
        self.store.save_batch(
            updated,
            transition=transition,
            expected_updated_at=batch.updated_at,
        )
        return updated

    def rollback(
        self,
        batch_id: str,
        *,
        actor: str,
        reason: str,
    ) -> tuple[ReleaseBatch, ReleaseRollbackPlan]:
        batch = self._batch(batch_id)
        updated, transition = transition_release_batch(
            batch,
            ReleaseBatchStatus.ROLLED_BACK,
            actor=actor,
            reason=reason,
            now=self._now(),
        )
        self.store.save_batch(
            updated,
            transition=transition,
            expected_updated_at=batch.updated_at,
        )
        target = (
            self.store.get_batch(batch.rollback_target_batch_id)
            if batch.rollback_target_batch_id else None)
        plan = ReleaseRollbackPlan(
            batch_id=batch.batch_id,
            rollback_target_batch_id=batch.rollback_target_batch_id,
            rollback_release_id=(
                target.runtime_release_id if target is not None else ""),
            rollback_release_hash=(
                target.runtime_release_hash if target is not None else ""),
            component_order=batch.compatibility.rollback_order,
            target_ids=tuple(
                item.target_id
                for item in self.store.list_acknowledgements(batch.batch_id)
                if item.status is not ReleaseTargetStatus.ROLLED_BACK
            ),
            reason=reason,
            metadata={
                "rollback_target_available": target is not None,
                "component_digests": {
                    item.name: item.digest for item in batch.components
                },
            },
        )
        return updated, plan

    def acknowledge_target(
        self,
        batch_id: str,
        *,
        target_id: str,
        status: ReleaseTargetStatus | str,
        effective_release_id: str = "",
        effective_release_hash: str = "",
        error: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> ReleaseTargetAcknowledgement:
        batch = self._batch(batch_id)
        selected_status = ReleaseTargetStatus(status)
        if (
            selected_status is ReleaseTargetStatus.ACTIVE
            and (
                effective_release_id != batch.runtime_release_id
                or effective_release_hash != batch.runtime_release_hash
            )
        ):
            selected_status = ReleaseTargetStatus.FAILED
            error = (
                error
                or "effective release does not match desired release")
        acknowledgement = ReleaseTargetAcknowledgement(
            target_id=target_id,
            batch_id=batch_id,
            status=selected_status,
            desired_release_id=batch.runtime_release_id,
            desired_release_hash=batch.runtime_release_hash,
            effective_release_id=effective_release_id,
            effective_release_hash=effective_release_hash,
            error=error,
            observed_at=self._now(),
            metadata=metadata or {},
        )
        self.store.save_acknowledgement(acknowledgement)
        return acknowledgement

    def route(
        self,
        batch_id: str,
        *,
        routing_key: str,
        current_batch_id: str = "",
        current_release_id: str = "",
        current_release_hash: str = "",
    ) -> ReleaseRoutingDecision:
        batch = self._batch(batch_id)
        bucket = canary_bucket(routing_key, batch.batch_id)
        if batch.status is ReleaseBatchStatus.ACTIVE:
            return ReleaseRoutingDecision(
                selected_batch_id=batch.batch_id,
                selected_release_id=batch.runtime_release_id,
                selected_release_hash=batch.runtime_release_hash,
                current_batch_id=current_batch_id,
                current_release_id=current_release_id,
                canary=False,
                bucket=bucket,
                reason="release is active",
            )
        if batch.status is not ReleaseBatchStatus.CANARY:
            return ReleaseRoutingDecision(
                selected_batch_id=current_batch_id,
                selected_release_id=current_release_id,
                selected_release_hash=current_release_hash,
                current_batch_id=current_batch_id,
                current_release_id=current_release_id,
                bucket=bucket,
                reason=(
                    "release status is "
                    f"{ReleaseBatchStatus(batch.status).value}"),
            )
        selected = (
            bucket * 100.0 < batch.traffic_percentage
            and batch.stage is not RolloutStage.SHADOW
        )
        return ReleaseRoutingDecision(
            selected_batch_id=(
                batch.batch_id if selected else current_batch_id),
            selected_release_id=(
                batch.runtime_release_id
                if selected else current_release_id),
            selected_release_hash=(
                batch.runtime_release_hash
                if selected else current_release_hash),
            current_batch_id=current_batch_id,
            current_release_id=current_release_id,
            canary=selected,
            bucket=bucket,
            reason=(
                "canary bucket selected"
                if selected else "current release retained"),
        )

    def candidate(
        self, candidate_id: str
    ) -> ReleaseCandidateRecord | None:
        return self.store.get_candidate(candidate_id)

    def batch(self, batch_id: str) -> ReleaseBatch | None:
        return self.store.get_batch(batch_id)

    def transitions(
        self, batch_id: str = ""
    ) -> tuple[ReleaseStateTransition, ...]:
        return self.store.list_transitions(batch_id)

    def acknowledgement(
        self, batch_id: str, target_id: str
    ) -> ReleaseTargetAcknowledgement | None:
        return next((
            item for item in self.store.list_acknowledgements(batch_id)
            if item.target_id == target_id
        ), None)

    def acknowledgements(
        self, batch_id: str
    ) -> tuple[ReleaseTargetAcknowledgement, ...]:
        return self.store.list_acknowledgements(batch_id)

    def propagation(self, batch_id: str) -> ReleasePropagationSummary:
        batch = self._batch(batch_id)
        values = self.store.list_acknowledgements(batch_id)
        confirmed = tuple(
            item.target_id for item in values
            if (
                item.status is ReleaseTargetStatus.ACTIVE
                and item.effective_release_id == batch.runtime_release_id
                and item.effective_release_hash
                == batch.runtime_release_hash
            )
        )
        pending = tuple(
            item.target_id for item in values
            if item.status is ReleaseTargetStatus.PENDING)
        failed = tuple(
            item.target_id for item in values
            if item.status in {
                ReleaseTargetStatus.FAILED,
                ReleaseTargetStatus.ROLLED_BACK,
            }
        )
        observed = tuple(sorted({
            item.effective_release_id for item in values
            if item.effective_release_id
        }))
        return ReleasePropagationSummary(
            batch_id=batch_id,
            desired_release_id=batch.runtime_release_id,
            desired_release_hash=batch.runtime_release_hash,
            confirmed_targets=confirmed,
            pending_targets=pending,
            failed_targets=failed,
            observed_release_ids=observed,
            complete=bool(values) and not pending and not failed,
            mixed=len(observed) > 1,
        )

    def _batch(self, batch_id: str) -> ReleaseBatch:
        batch = self.store.get_batch(batch_id)
        if batch is None:
            raise ReleaseLifecycleError(f"未知 Release batch: {batch_id}")
        return batch

    def _now(self) -> float:
        if callable(self._clock):
            return float(self._clock())
        return time.time()


def _canary_policy(
    recommendation: ReleaseRecommendation | None,
) -> ReleaseCanaryPolicy:
    plan = recommendation.rollout_plan if recommendation is not None else None
    if plan is None:
        return ReleaseCanaryPolicy()
    return ReleaseCanaryPolicy(
        traffic_percentage=plan.traffic_percentage,
        observation_window_seconds=plan.observation_window_seconds,
        min_samples=plan.min_samples,
        rollback_on_success_rate_below=(
            plan.rollback_on_success_rate_below),
        rollback_on_error_rate_above=(
            plan.rollback_on_error_rate_above),
        rollback_on_p95_latency_ms_above=(
            plan.rollback_on_p95_latency_ms_above),
    )


def _digest(value: object) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


__all__ = ["ReleaseControlPlane"]
