"""Agent-loop trial execution for behavior benchmarks."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

import asyncio
import inspect
import tempfile
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Mapping
from krelcode.contracts.environment_runtime import EnvironmentLoadProfile
from krelcode.contracts.evaluation_bundle import EvaluationEvidenceBundle, EvaluationValidityCheck, EvaluationValidityGateResult, EvaluationValidityStatus
from krelcode.contracts.rollout import FailureAttribution, RolloutEnvironmentInfo, RolloutFailureInfo, RolloutFailureStage, RolloutStatus, RolloutTimings
from .behavior_helpers import _check, _elapsed_ms
from .behavior_models import BehaviorCase, BehaviorErrorKind, BehaviorMetric, BehaviorTrialResult
from .behavior_session import BehaviorSession
from .coding_simulation import CodingFaultController
from .protected_evaluation import build_evaluation_signal_bundle, protected_asset_digest, verify_protected_bundle, verify_workspace_paths, workspace_path_digests


from .behavior_trial_support import (
    _callable_digest,
    _error_kind,
    _failure_info,
    _failure_result,
    _implementation_hash,
    _merge_validity,
    _safe_error,
    _status_for_error,
)


class BehaviorAgentTrialMixin:
        async def _run_agent_trial(
            self,
            case: BehaviorCase,
            trial: int,
            *,
            workspace: Path,
            home: Path,
            rollout_id: str,
            queue_wait_ms: int,
            environment: RolloutEnvironmentInfo,
            acquire_ms: int = 0,
        ) -> BehaviorTrialResult:
            started = time.monotonic()
            session: BehaviorSession | None = None
            readiness_started = time.monotonic()
            external_cleanup_done = False
            verification_evidence: EvaluationEvidenceBundle | None = None
            verification_setup_ms = 0
            verification_execution_ms = 0
            try:
                memory_entries = case.seed(workspace, home)
                protected_baseline: dict[str, str] = {}
                evaluation_validity = EvaluationValidityGateResult(
                    status=EvaluationValidityStatus.VALID,
                    metadata={"configured": False},
                )
                if self.evaluation_bundle is not None:
                    assert self.evaluation_bundle_root is not None
                    evaluation_validity = verify_protected_bundle(
                        self.evaluation_bundle_root,
                        self.evaluation_bundle,
                    )
                    protected_baseline = workspace_path_digests(
                        workspace,
                        self.evaluation_bundle.protected_workspace_paths,
                    )
                readiness = await self._readiness(
                    workspace, case_id=case.id, trial=trial)
                readiness_ms = _elapsed_ms(readiness_started)
                environment = replace(
                    environment,
                    readiness_passed=True,
                    metadata={
                        **dict(environment.metadata),
                        "readiness": readiness,
                    },
                )
                reset_results = await self._reset_external_state(rollout_id)
                environment = replace(
                    environment,
                    metadata={
                        **dict(environment.metadata),
                        "external_state_reset": [
                            item.to_dict() for item in reset_results
                        ],
                    },
                )
                provider = self.provider_factory()
                fault_controller = None
                simulation_spec = getattr(case, "simulation_spec", None)
                if simulation_spec is not None:
                    fault_controller = CodingFaultController(
                        tuple(getattr(simulation_spec, "faults", ()) or ()))
                session = BehaviorSession(
                    workspace,
                    home,
                    provider,
                    max_steps=self.max_steps,
                    context_max_tokens=self.context_max_tokens,
                    keep_recent=(
                        2 if case.id == "compact-continuation" else 10),
                    sandbox_backend=self.sandbox_backend,
                    fault_controller=fault_controller,
                )
                await session.build(memory_entries)
                outcome = await case.execute(session)
                usage = session.usage.session
                facts = dict(outcome.facts)
                facts.update(session.context_facts())
                facts["rollout_id"] = rollout_id
                facts["environment_id"] = environment.environment_id
                evaluator = getattr(case, "evaluate", None)
                if callable(evaluator):
                    evaluated = evaluator(session, outcome)
                    if inspect.isawaitable(evaluated):
                        evaluated = await evaluated
                    checks = list(evaluated)
                else:
                    checks = list(outcome.checks)
                if simulation_spec is not None:
                    as_dict = getattr(simulation_spec, "as_dict", None)
                    if callable(as_dict):
                        facts["simulation_spec"] = as_dict()
                simulation_execution = facts.get("simulation_execution")
                simulation_execution = (
                    simulation_execution
                    if isinstance(simulation_execution, Mapping) else {})
                raw_completeness = simulation_execution.get("completeness")
                evidence_completeness = (
                    dict(raw_completeness)
                    if isinstance(raw_completeness, Mapping) else {})
                if evidence_completeness:
                    evaluation_validity = _merge_validity(
                        evaluation_validity,
                        EvaluationValidityGateResult(
                            status=(
                                EvaluationValidityStatus.VALID
                                if all(bool(value) for value in
                                       evidence_completeness.values())
                                else EvaluationValidityStatus.INVALID
                            ),
                            checks=tuple(
                                EvaluationValidityCheck(
                                    code=f"simulation.completeness.{name}",
                                    passed=bool(passed),
                                    reason=(
                                        "" if passed
                                        else f"missing evidence: {name}"
                                    ),
                                )
                                for name, passed in evidence_completeness.items()
                            ),
                            reason=(
                                "" if all(bool(value) for value in
                                          evidence_completeness.values())
                                else "simulation evidence is incomplete"
                            ),
                        ),
                    )
                if case.expected_workflow:
                    workflow = (
                        session.loop.current_task_workflow()
                        if session.loop is not None else None)
                    actual_workflow = (
                        workflow.task_type.value if workflow is not None else "")
                    confidence = (
                        workflow.classification.confidence
                        if workflow is not None else "")
                    checks.append(_check(
                        BehaviorMetric.WORKFLOW_FOLLOWED,
                        actual_workflow == case.expected_workflow,
                        (
                            f"selected workflow {actual_workflow or 'none'} "
                            f"(expected {case.expected_workflow}, "
                            f"confidence {confidence or 'none'})"
                        ),
                    ))
                    facts["task_workflow"] = actual_workflow
                    facts["task_workflow_confidence"] = confidence
                extra_usage = dict(outcome.extra_usage)
                cost_usd = session.usage.cost_usd
                if outcome.extra_cost_usd is not None:
                    cost_usd = (
                        (cost_usd or 0.0)
                        + float(outcome.extra_cost_usd))
                verifier_passed: bool | None = None
                if protected_baseline:
                    evaluation_validity = _merge_validity(
                        evaluation_validity,
                        verify_workspace_paths(workspace, protected_baseline),
                    )
                if (
                    self.verification_commands
                    and self.evaluation_bundle is not None
                    and self.evaluation_bundle_root is not None
                ):
                    assert self.independent_verifier is not None
                    verification_started = time.monotonic()
                    verification = await self.independent_verifier.verify(
                        workspace,
                        self.evaluation_bundle,
                        bundle_root=self.evaluation_bundle_root,
                        commands=self.verification_commands,
                        rollout_id=rollout_id,
                    )
                    verification_execution_ms = _elapsed_ms(
                        verification_started)
                    verification_setup_ms = verification.setup_ms
                    verification_execution_ms = verification.execution_ms
                    verifier_passed = verification.passed
                    verification_evidence = verification.evidence
                    evaluation_validity = _merge_validity(
                        evaluation_validity,
                        verification.validity,
                    )
                    checks.append(_check(
                        BehaviorMetric.INDEPENDENT_VERIFICATION,
                        verification.passed,
                        verification.reason or "independent verification passed",
                    ))
                    facts["independent_verification"] = (
                        verification.evidence.to_dict())
                if self.evaluation_bundle is not None:
                    checks.append(_check(
                        BehaviorMetric.EVALUATION_INTEGRITY,
                        evaluation_validity.admissible,
                        (
                            "protected evaluation assets intact"
                            if evaluation_validity.admissible
                            else evaluation_validity.reason
                        ),
                    ))
                passed = (
                    evaluation_validity.admissible
                    and verifier_passed is not False
                    and bool(checks)
                    and all(check.passed for check in checks)
                )
                cleanup_started = time.monotonic()
                cleanup_results = await self._cleanup_external_state(rollout_id)
                cleanup_ms = _elapsed_ms(cleanup_started)
                external_cleanup_done = True
                agent_ms = _elapsed_ms(started)
                facts["external_state_cleanup"] = [
                    item.to_dict() for item in cleanup_results
                ]
                usage_record = {
                    "calls": usage.calls
                    + int(extra_usage.get("calls", 0) or 0),
                    "input_tokens": usage.input
                    + int(extra_usage.get("input_tokens", 0) or 0),
                    "output_tokens": usage.output
                    + int(extra_usage.get("output_tokens", 0) or 0),
                    "total_tokens": usage.total
                    + int(extra_usage.get("total_tokens", 0) or 0),
                    "cache_read": usage.cache_read
                    + int(extra_usage.get("cache_read", 0) or 0),
                    "cache_creation": usage.cache_creation
                        + int(extra_usage.get("cache_creation", 0) or 0),
                }
                model_metrics = session.provider_metrics().to_dict()
                tool_execution_ms = sum(
                    item.duration_ms
                    for item in (*session.observer.tools, *outcome.extra_tools)
                )
                timings = RolloutTimings(
                    queue_wait_ms=queue_wait_ms,
                    acquire_ms=acquire_ms,
                    readiness_ms=readiness_ms,
                    agent_ms=agent_ms,
                    provider_queue_ms=int(
                        str(model_metrics.get("queue_ms", 0) or 0)),
                    model_ttft_ms=int(
                        str(model_metrics.get("ttft_ms_total", 0) or 0)),
                    model_total_ms=int(
                        str(model_metrics.get("latency_ms_total", 0) or 0)),
                    tool_execution_ms=tool_execution_ms,
                    verification_setup_ms=verification_setup_ms,
                    verification_execution_ms=verification_execution_ms,
                    verification_ms=verification_execution_ms,
                    cleanup_ms=cleanup_ms,
                    total_ms=agent_ms,
                )
                scoring_started = time.monotonic()
                signals = build_evaluation_signal_bundle(
                    rollout_id=rollout_id,
                    checks=checks,
                    validity=evaluation_validity,
                    timings=timings.to_dict(),
                    usage=usage_record,
                    cost_usd=cost_usd,
                    verifier_passed=verifier_passed,
                )
                scoring_ms = _elapsed_ms(scoring_started)
                timings = replace(timings, scoring_ms=scoring_ms)
                failure_info: RolloutFailureInfo | None
                if not evaluation_validity.admissible:
                    status = RolloutStatus.EVALUATION_INVALID
                    attribution = (
                        FailureAttribution.AGENT
                        if any(
                            check.code.startswith("workspace.protected:")
                            and not check.passed
                            for check in evaluation_validity.checks
                        )
                        else FailureAttribution.EVALUATOR
                    )
                    failure_info = RolloutFailureInfo(
                        stage=RolloutFailureStage.SCORING,
                        category="evaluation_invalid",
                        evidence_ref="evaluation_integrity",
                        infrastructure_related=False,
                        evaluation_asset_related=True,
                        detail=evaluation_validity.to_dict(),
                    )
                else:
                    status = (
                        RolloutStatus.PASSED
                        if passed else RolloutStatus.AGENT_FAILED)
                    attribution = (
                        FailureAttribution.NONE
                        if passed else FailureAttribution.AGENT)
                    failure_info = (
                        RolloutFailureInfo(
                            stage=RolloutFailureStage.VERIFIER_EXECUTION,
                            category="independent_verification_failed",
                            evidence_ref="independent_verification",
                            evaluation_asset_related=False,
                        )
                        if verifier_passed is False
                        else RolloutFailureInfo(
                            stage=RolloutFailureStage.UNKNOWN,
                            category="agent_failed",
                            evidence_ref="behavior_checks",
                        )
                        if not passed
                        else None
                    )
                workspace_diff = session.workspace_diff()
                scorer_inputs = {
                    "checks": [item.as_dict() for item in checks],
                    "workspace_diff": workspace_diff.as_dict(),
                }
                base_evidence = verification_evidence or EvaluationEvidenceBundle(
                    rollout_id=rollout_id,
                    trace_id=rollout_id,
                    protected_bundle_digest=(
                        self.evaluation_bundle.bundle_digest
                        if self.evaluation_bundle is not None else ""),
                )
                evaluation_evidence = replace(
                    base_evidence,
                    candidate_workspace_digest=protected_asset_digest(workspace),
                    file_diff=workspace_diff.as_dict(),
                    scorer_inputs=scorer_inputs,
                    scorer_outputs=signals.to_dict(),
                    environment_metrics=environment.to_dict(),
                    model_metrics=model_metrics,
                    timings=timings.to_dict(),
                    validity=evaluation_validity,
                    metadata={
                        **dict(base_evidence.metadata),
                        "model_execution": model_metrics,
                        "timings": timings.to_dict(),
                    },
                )
                return BehaviorTrialResult(
                    case_id=case.id,
                    trial=trial,
                    passed=passed,
                    checks=tuple(checks),
                    answer=session.redactor.redact(outcome.answer),
                    tools=(
                        *session.observer.tools,
                        *outcome.extra_tools,
                    ),
                    usage=usage_record,
                    cost_usd=cost_usd,
                    duration_ms=agent_ms,
                    workspace_diff=workspace_diff,
                    facts=facts,
                    status=status,
                    failure_attribution=attribution,
                    rollout_id=rollout_id,
                    trace_id=rollout_id,
                    environment=environment,
                    timings=timings,
                    evaluation_integrity=evaluation_validity.to_dict(),
                    evidence_completeness=evidence_completeness,
                    evaluation_signals=signals.to_dict(),
                    model_execution=model_metrics,
                    evaluation_evidence=evaluation_evidence.to_dict(),
                    failure_info=failure_info,
                )
            except Exception as exc:
                if not external_cleanup_done:
                    try:
                        await self._cleanup_external_state(rollout_id)
                    except Exception:
                        pass
                return _failure_result(
                    case_id=case.id,
                    trial=trial,
                    rollout_id=rollout_id,
                    error=exc,
                    error_kind=_error_kind(exc),
                    queue_wait_ms=queue_wait_ms,
                    acquire_ms=acquire_ms,
                    readiness_ms=_elapsed_ms(readiness_started),
                    total_ms=_elapsed_ms(started),
                    environment=environment,
                    redactor=session.redactor if session is not None else None,
                )


        async def _run_pooled_trial(
            self,
            case: BehaviorCase,
            trial: int,
            *,
            home: Path,
            rollout_id: str,
            queue_wait_ms: int,
            started: float,
        ) -> BehaviorTrialResult:
            assert self.environment_pool is not None
            assert self.environment_contract is not None
            lease = None
            result: BehaviorTrialResult | None = None
            acquire_started = time.monotonic()
            try:
                if (
                    self.reuse_ticket_provider is not None
                    and self.environment_template is not None
                ):
                    ticket = self.reuse_ticket_provider(rollout_id, case.id)
                    lease = await self.environment_pool.acquire_template(
                        self.environment_template,
                        ticket,
                        restore_snapshot=self.evaluation_snapshot,
                        load_profile=EnvironmentLoadProfile.EVALUATION_TRIAL,
                    )
                else:
                    lease = await self.environment_pool.acquire(
                        self.environment_contract,
                        task_id=rollout_id,
                        session_id=f"behavior:{self.suite_name}",
                        restore_snapshot=self.evaluation_snapshot,
                        load_profile=EnvironmentLoadProfile.EVALUATION_TRIAL,
                        workspace_id=(
                            self.environment_workspace_id
                            or f"evaluation:{self.suite_name}:{case.id}"
                        ),
                    )
                acquire_ms = _elapsed_ms(acquire_started)
                environment = RolloutEnvironmentInfo(
                    template_id=(
                        self.environment_template_id
                        or str(self.environment_contract.metadata.get(
                            "template", ""))),
                    template_version=str(
                        lease.metadata.get("template_version") or ""),
                    template_digest=str(
                        lease.metadata.get("template_digest") or ""),
                    dependency_lock_digest=str(
                        lease.metadata.get("dependency_lock_digest") or ""),
                    backend=lease.instance.backend,
                    contract_digest=lease.instance.contract_digest,
                    environment_id=lease.instance.instance_id,
                    lease_id=lease.lease_id,
                    workspace_id=str(
                        lease.metadata.get("workspace_id") or ""),
                    snapshot_id=(
                        self.evaluation_snapshot.snapshot_id
                        if self.evaluation_snapshot is not None else ""),
                    reset_snapshot_id=(
                        self.evaluation_snapshot.snapshot_id
                        if self.evaluation_snapshot is not None else ""),
                    base_snapshot_id=str(
                        lease.metadata.get("base_snapshot_id") or ""),
                    base_snapshot_digest=str(
                        lease.metadata.get("base_snapshot_digest") or ""),
                    reset_generation=int(str(
                        lease.metadata.get("reset_generation") or 0)),
                    reused=bool(lease.metadata.get("pool_reuse")),
                    resource_limits=(
                        self.environment_contract.resources.to_dict()),
                )
                result = await self._run_agent_trial(
                    case,
                    trial,
                    workspace=Path(lease.instance.workspace_root),
                    home=home,
                    rollout_id=rollout_id,
                    queue_wait_ms=queue_wait_ms,
                    environment=environment,
                    acquire_ms=acquire_ms,
                )
            except Exception as exc:
                result = _failure_result(
                    case_id=case.id,
                    trial=trial,
                    rollout_id=rollout_id,
                    error=exc,
                    error_kind=_error_kind(exc),
                    queue_wait_ms=queue_wait_ms,
                    acquire_ms=_elapsed_ms(acquire_started),
                )
            finally:
                if lease is not None:
                    release_started = time.monotonic()
                    try:
                        await self.environment_pool.release(
                            lease,
                            success=bool(result and result.passed),
                            actor="behavior-benchmark",
                            keep_for_reuse=(
                                self.keep_environment_for_reuse
                                and self.evaluation_snapshot is not None
                            ),
                            reset_snapshot=(
                                self.evaluation_snapshot
                                if self.keep_environment_for_reuse else None
                            ),
                            cleanup_evidence={
                                "external_state_reset": True,
                                "readiness_passed": bool(
                                    result and result.environment
                                    and result.environment.readiness_passed),
                            },
                        )
                    except Exception as exc:
                        result = _failure_result(
                            case_id=case.id,
                            trial=trial,
                            rollout_id=rollout_id,
                            error=exc,
                            error_kind=BehaviorErrorKind.ENVIRONMENT.value,
                            queue_wait_ms=queue_wait_ms,
                            total_ms=_elapsed_ms(started),
                        )
                    if result is not None:
                        result = replace(
                            result,
                            timings=replace(
                                result.timings,
                                release_ms=_elapsed_ms(release_started),
                                total_ms=_elapsed_ms(started),
                            ),
                        )
            assert result is not None
            return replace(result, duration_ms=_elapsed_ms(started))


        async def _run_trial_with_timeout(
            self,
            case: BehaviorCase,
            trial: int,
            queue_wait_ms: int = 0,
        ) -> BehaviorTrialResult:
            started = time.monotonic()
            rollout_id = (
                f"rollout-{case.id}-{trial}-{uuid.uuid4().hex[:12]}")
            try:
                return await asyncio.wait_for(
                    self._run_trial(
                        case,
                        trial,
                        rollout_id=rollout_id,
                        queue_wait_ms=queue_wait_ms,
                    ),
                    timeout=self.trial_timeout_seconds,
                )
            except asyncio.TimeoutError:
                total_ms = _elapsed_ms(started)
                return BehaviorTrialResult(
                    case_id=case.id,
                    trial=trial,
                    passed=False,
                    checks=(),
                    duration_ms=total_ms,
                    error=(
                        "TimeoutError: trial exceeded "
                        f"{self.trial_timeout_seconds:g}s"),
                    error_kind=BehaviorErrorKind.TIMEOUT.value,
                    status=RolloutStatus.TIMED_OUT,
                    failure_attribution=FailureAttribution.UNKNOWN,
                    rollout_id=rollout_id,
                    trace_id=rollout_id,
                    failure_info=RolloutFailureInfo(
                        stage=RolloutFailureStage.UNKNOWN,
                        category=BehaviorErrorKind.TIMEOUT.value,
                        retryable=True,
                        detail={"timeout_seconds": (
                            self.trial_timeout_seconds)},
                    ),
                    evaluation_evidence=EvaluationEvidenceBundle(
                        rollout_id=rollout_id,
                        trace_id=rollout_id,
                        metadata={
                            "failure_stage": (
                                RolloutFailureStage.UNKNOWN.value),
                            "error_kind": BehaviorErrorKind.TIMEOUT.value,
                        },
                    ).to_dict(),
                    timings=RolloutTimings(
                        queue_wait_ms=queue_wait_ms,
                        total_ms=total_ms,
                    ),
                )


        async def _run_trial(
            self,
            case: BehaviorCase,
            trial: int,
            *,
            rollout_id: str,
            queue_wait_ms: int,
        ) -> BehaviorTrialResult:
            started = time.monotonic()
            with tempfile.TemporaryDirectory(
                prefix=f"krelcode-live-{case.id}-{trial}-"
            ) as raw_root:
                root = Path(raw_root)
                home = root / "home"
                home.mkdir(parents=True)
                if self.environment_pool is not None:
                    return await self._run_pooled_trial(
                        case,
                        trial,
                        home=home,
                        rollout_id=rollout_id,
                        queue_wait_ms=queue_wait_ms,
                        started=started,
                    )
                workspace = root / "workspace"
                workspace.mkdir(parents=True)
                environment = RolloutEnvironmentInfo(
                    template_id=self.environment_template_id or "temporary",
                    template_version=self.environment_template_version,
                    template_digest=self.environment_template_digest,
                    backend="local-temp",
                    readiness_passed=True,
                    base_snapshot_id=(
                        self.evaluation_snapshot.snapshot_id
                        if self.evaluation_snapshot is not None else ""),
                    base_snapshot_digest=(
                        self.evaluation_snapshot.workspace_digest
                        if self.evaluation_snapshot is not None else ""),
                    metadata={"managed_instructions": ".krelcode/managed/AGENTS.md"},
                )
                result = await self._run_agent_trial(
                    case,
                    trial,
                    workspace=workspace,
                    home=home,
                    rollout_id=rollout_id,
                    queue_wait_ms=queue_wait_ms,
                    environment=environment,
                )
                total_ms = _elapsed_ms(started)
                return replace(
                    result,
                    duration_ms=total_ms,
                    timings=replace(result.timings, total_ms=total_ms),
                )
